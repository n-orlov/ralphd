"""PRD A.3: the launches of a run and the one ending of each.

The record, a resume and docker are the three ways a launch ends. Docker is a
script of this module that answers what a test tells it to, and the two looks
that show a death are timed by a clock the test moves.
"""

from __future__ import annotations

import fcntl
import json
import os
import sys
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ralphd.cli import callbacks_launches, callbacks_process, callbacks_register
from ralphd.cli import main as cli_main
from ralphd.cli.callbacks_launches import (
    DockerWatch,
    add_launch,
    ensure_run_file,
    set_container,
    take_back,
)
from ralphd.cli.callbacks_reader import Position, read_run, record_size
from ralphd.cli.callbacks_store import Run, Store
from ralphd.cli.operator_stop import write_operator_stop
from ralphd.engine.state import (
    NAMESPACE_FILE,
    write_docker_reap,
    write_run_namespace,
)
from tests.component.cli.test_cli_docker import STUB_DOCKER, ctl  # noqa: F401  (fixture)
from tests.docker_boundary import InProcessCtl, fake_docker_installed

CONTAINER = "0123456789abcdef" * 4
OTHER = "fedcba9876543210" * 4  # another container of the same run
STARTED = datetime(2026, 1, 2, 3, 0, 0, tzinfo=UTC)

# every answer docker can give, and the ways it can give none
FAKE_DOCKER = """#!/bin/sh
here=$(dirname "$0")
printf '%s|%s|%s\\n' "$*" "${DOCKER_HOST-unset}" "${DOCKER_CONTEXT-unset}" >> "$here/asked"
for name; do :; done
case $(cat "$here/answer") in
  running) echo true ;;
  exited) echo false ;;
  absent) echo "Error response from daemon: No such object: $name" >&2; exit 1 ;;
  unreachable) echo "Cannot connect to the Docker daemon" >&2; exit 1 ;;
  refused) echo "permission denied while trying to connect" >&2; exit 1 ;;
  malformed) echo maybe ;;
  hang) exec cat "$here/never" ;;
esac
"""


def stamp(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


class Clock:
    def __init__(self) -> None:
        self.passed = 0.0

    def __call__(self) -> float:
        return self.passed

    def now(self) -> datetime:
        return STARTED + timedelta(seconds=600 + self.passed)


class FakeDocker:
    def __init__(self, directory: Path) -> None:
        directory.mkdir()
        os.mkfifo(directory / "never")  # nobody writes it: `hang` never answers
        self.path = directory / "docker"
        self.path.write_text(FAKE_DOCKER)
        self.path.chmod(0o755)
        self.log = directory / "asked"
        self.answer("exited")

    @classmethod
    def at(cls, directory: Path) -> FakeDocker:
        """The docker that is already in `directory`."""
        self = cls.__new__(cls)
        self.path, self.log = directory / "docker", directory / "asked"
        return self

    def answer(self, what: str) -> None:
        (self.path.parent / "answer").write_text(what)

    def asked(self) -> list[tuple[str, str, str]]:
        if not self.log.exists():
            return []
        return [tuple(line.split("|")) for line in self.log.read_text().splitlines()]

    def env(self) -> dict[str, str]:
        return {"RALPHD_DOCKER": str(self.path), "PATH": os.environ["PATH"],
                "DOCKER_HOST": "tcp://docker.example.invalid:2375"}


class Case:
    """One run, its callbacks directory, a fake docker and a fake clock."""

    def __init__(self, tmp_path: Path, state: str = "state") -> None:
        self.directory = tmp_path / state / "runs" / "my-run"
        self.directory.mkdir(parents=True)
        self.configs = tmp_path / state / "configs" / "my-run"
        self.run = Run.at(tmp_path / state, "my-run")
        self.store = Store(tmp_path / "callbacks")
        fake = tmp_path / "fake-docker"  # one for both state directories
        self.docker = FakeDocker(fake) if not fake.exists() else FakeDocker.at(fake)
        self.clock = Clock()
        self.lines = 0

    # -- what the job and ralphctl write -----------------------------------

    def record(self, type_: str = "iteration.start", **fields) -> None:
        self.lines += 1
        event = {"id": self.lines, "ts": stamp(STARTED), "type": type_, **fields}
        with (self.directory / "events.jsonl").open("a") as handle:
            handle.write(json.dumps(event) + "\n")

    def size(self) -> int:
        return record_size(self.directory)

    def recorded(self, prefix: str) -> None:
        """What `start` leaves in the run's config directory."""
        self.configs.mkdir(parents=True, exist_ok=True)
        write_docker_reap(self.configs, "caller", "start")
        write_run_namespace(self.configs, prefix, None)

    def host(self, **fields) -> None:
        document = {"runId": "my-run", "container": CONTAINER,
                    "startedAt": stamp(STARTED), "recordOffset": 0, **fields}
        (self.directory / "host.json").write_text(json.dumps(
            {key: value for key, value in document.items() if value is not None}))

    def names(self, container: str | None) -> None:
        """The container that `namespace.json` records, under the default prefix."""
        self.configs.mkdir(parents=True, exist_ok=True)
        write_run_namespace(self.configs, "ralphd", container)

    def stopped(self, container: str | None = CONTAINER, action: str = "stop") -> None:
        """What `ralphctl` records of an operator's stop."""
        control = self.directory.parent.parent / "control" / "my-run"
        write_operator_stop(control, "my-run", container, action, "by hand")

    # -- the callbacks side -------------------------------------------------

    def register(self) -> None:
        with self.store.registry() as reg:
            ensure_run_file(self.store, reg, self.run)

    def resume(self):
        with self.store.registry() as reg:
            return add_launch(self.store, reg, self.run, self.size(), now=self.clock.now())

    def failed_resume(self, added) -> None:
        with self.store.registry() as reg:
            take_back(self.store, reg, self.run, added)

    def launches(self) -> list[dict]:
        return self.store.run_file(self.run)["launches"]

    def watch(self, **kwargs) -> DockerWatch:
        return DockerWatch(self.store, clock=self.clock, now=self.clock.now, **kwargs)

    def look(self, watch: DockerWatch, after: float = 0.0) -> bool:
        self.clock.passed += after
        return watch.look(self.run, self.docker.env())

    def find_death(self) -> None:
        watch = self.watch()
        assert not self.look(watch)
        assert self.look(watch, after=60)

    def read(self, position: Position | None = None):
        return read_run(self.run, position or Position(), launches=self.launches(),
                        now=self.clock.now())

    def endings(self) -> list[tuple[str, str]]:
        return [(event.reason, event.id) for event in self.read().events
                if event.type == "run_ended"]

    def reasons(self) -> list[str]:
        return [reason for reason, _ in self.endings()]


@pytest.fixture
def case(tmp_path):
    case = Case(tmp_path)
    case.names(CONTAINER)
    case.host()
    case.record("budget_seeded")
    case.register()
    return case


# -- docker's table -----------------------------------------------------------

def test_nothing_is_asked_while_the_launch_lock_is_held(case):
    watch = case.watch()
    with case.store.launch_lock(case.run):
        assert not case.look(watch)
        assert not case.look(watch, after=60)
    assert case.docker.asked() == []
    assert case.reasons() == []


def resume_would_wait(case) -> bool:
    """Whether a `resume` would wait for the run's launch lock now."""
    with (case.store.root / "runs" / f"{case.run.key}.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


@pytest.mark.parametrize("number", [1, 2], ids=["first-look", "confirming-look"])
def test_a_look_keeps_the_launch_lock_until_docker_runs_and_no_longer(
        case, monkeypatch, number):
    watch = case.watch()
    if number == 2:
        assert not case.look(watch)
    real_sh, seen = cli_main.sh, []

    def sh(cmd, *, started, **kwargs):
        def now_started():
            seen.append(("docker runs", resume_would_wait(case)))
            started()
            seen.append(("and answers", resume_would_wait(case)))

        seen.append(("before docker", resume_would_wait(case)))
        return real_sh(cmd, started=now_started, **kwargs)

    monkeypatch.setattr(cli_main, "sh", sh)
    assert case.look(watch, after=60) == (number == 2)
    assert seen == [("before docker", True), ("docker runs", True), ("and answers", False)]
    assert not resume_would_wait(case)


def test_docker_neither_waits_for_nor_inherits_the_launch_lock(case):
    """This docker answers only once it had the lock for itself, which it never
    gets if the look, or docker by inheritance, keeps it."""
    lock = case.store.root / "runs" / f"{case.run.key}.lock"
    inherited = case.docker.path.parent / "inherited"
    case.docker.path.write_text(f"""#!{sys.executable}
import fcntl, os
fds = [os.path.realpath(f"/proc/self/fd/{{fd}}") for fd in os.listdir("/proc/self/fd")]
with open({str(inherited)!r}, "a") as note:
    note.write("".join(fd + "\\n" for fd in fds if fd.endswith(".lock")))
with open({str(lock)!r}, "a") as handle:
    fcntl.flock(handle, fcntl.LOCK_EX)
print("false")
""")
    case.find_death()
    assert case.reasons() == ["container_died"]
    assert inherited.read_text() == ""


@pytest.mark.parametrize("moment", ["as soon as docker runs", "while docker answers",
                                    "and still holds it at the answer"])
@pytest.mark.parametrize("number", [1, 2], ids=["first-look", "confirming-look"])
def test_a_look_during_which_the_launch_lock_was_taken_counts_for_nothing(
        case, monkeypatch, number, moment):
    """As a `resume` that is refused: it takes the lock and leaves the latest
    launch as it was. The look holds no lock once docker runs, so it cannot keep
    it out."""
    watch = case.watch()
    if number == 2:
        assert not case.look(watch)
    asked, held = len(case.docker.asked()), []

    def take():
        if not held:
            assert not resume_would_wait(case)
            held.append(case.store.launch_lock(case.run))
            if moment != "and still holds it at the answer":
                held[0].release()

    ask = callbacks_launches.ask_docker

    def ask_meanwhile(run, launch, env, limit, started):
        def now_started():
            started()
            if moment == "as soon as docker runs":
                take()

        answer = ask(run, launch, env, limit, now_started)
        take()
        return answer

    with monkeypatch.context() as patch:
        patch.setattr(callbacks_launches, "ask_docker", ask_meanwhile)
        assert not case.look(watch, after=60)
    held[0].release()
    assert len(case.docker.asked()) == asked + 1
    assert case.reasons() == []

    assert not case.look(watch, after=60), "a first look again"
    assert case.look(watch, after=60)
    assert case.reasons() == ["container_died"]


def test_no_launch_begins_while_a_death_is_written(case):
    refused = []

    def now():
        refused.append(resume_would_wait(case))
        return case.clock.now()

    watch = DockerWatch(case.store, clock=case.clock, now=now)
    assert not case.look(watch)
    assert case.look(watch, after=60)
    assert refused == [True]
    assert not resume_would_wait(case)


def test_a_running_container_ends_nothing(case):
    case.docker.answer("running")
    watch = case.watch()
    assert not case.look(watch)
    assert not case.look(watch, after=60)
    assert len(case.docker.asked()) == 2
    assert case.reasons() == []


@pytest.mark.parametrize("answer", ["unreachable", "refused", "malformed", "hang", "no client"])
def test_an_unknown_answer_decides_nothing_and_is_asked_again(case, answer):
    env = case.docker.env()
    if answer == "no client":
        env["RALPHD_DOCKER"] = str(case.docker.path.parent / "no-such-docker")
    else:
        case.docker.answer(answer)
    watch = case.watch(limit=1.0) if answer == "hang" else case.watch()
    for _ in range(2):
        case.clock.passed += 60
        assert not watch.look(case.run, env)
        assert not resume_would_wait(case)
    assert case.reasons() == []
    # asked again: once docker answers, the two looks start. The short limit was for
    # the docker that hangs; a slow machine takes longer than that to start one.
    watch.limit = case.watch().limit
    case.docker.answer("exited")
    assert not case.look(watch, after=60)
    assert case.look(watch, after=60)


@pytest.mark.parametrize("first, second", [("exited", "exited"), ("absent", "absent"),
                                           ("exited", "absent")])
def test_two_looks_sixty_seconds_apart_end_the_launch(case, first, second):
    watch = case.watch()
    case.docker.answer(first)
    assert not case.look(watch)
    assert case.reasons() == []
    case.docker.answer(second)
    assert not case.look(watch, after=59)  # too soon: the first look stands
    assert case.reasons() == []
    assert case.look(watch, after=1)
    assert case.reasons() == ["container_died"]


def test_a_record_that_grew_makes_it_the_first_time_again(case):
    watch = case.watch()
    assert not case.look(watch)
    case.record()
    assert not case.look(watch, after=60)
    assert not case.look(watch, after=59)
    assert case.look(watch, after=1)


@pytest.mark.parametrize("grows_at", [0, 1, 2])
def test_a_line_added_while_docker_answers_counts_as_growth_once(case, monkeypatch, grows_at):
    """The look that sees the line is the first time again (if it was not the
    first already), and the next one 60 s later finds the record at rest."""
    looks = []

    def ask(*_args):
        if len(looks) == grows_at:
            case.record()
        return cli_main.CONTAINER_EXITED

    monkeypatch.setattr(callbacks_launches, "ask_docker", ask)
    watch = case.watch()
    if grows_at == 2:  # a look too soon does not hide the line either
        looks.append(case.look(watch))
        looks.append(case.look(watch, after=30))
    elif grows_at == 1:
        looks.append(case.look(watch))
    looks.append(case.look(watch, after=60))
    assert not any(looks)
    assert case.reasons() == []
    assert not case.look(watch, after=59)
    assert case.look(watch, after=1)
    assert case.reasons() == ["container_died"]


@pytest.mark.parametrize("answer", ["running", "unreachable"])
def test_another_answer_in_between_makes_it_the_first_time_again(case, answer):
    watch = case.watch()
    assert not case.look(watch)
    case.docker.answer(answer)
    assert not case.look(watch, after=30)
    case.docker.answer("exited")
    assert not case.look(watch, after=30)
    assert case.reasons() == []
    assert case.look(watch, after=60)


def test_docker_is_asked_with_the_registrations_settings_about_the_container(case, monkeypatch):
    monkeypatch.setenv("DOCKER_CONTEXT", "of-this-process")
    limits = []
    real_sh = cli_main.sh

    def spy(cmd, **kwargs):
        limits.append(kwargs.get("timeout"))
        return real_sh(cmd, **kwargs)

    monkeypatch.setattr(cli_main, "sh", spy)
    case.look(case.watch())
    assert case.docker.asked() == [(f"inspect --format {{{{.State.Running}}}} {CONTAINER}",
                                    "tcp://docker.example.invalid:2375", "unset")]
    assert limits == [10.0]


@pytest.mark.parametrize("container", [None, "", "ralphd-my-run", "0123456789a", "a" * 65, 7])
def test_a_launch_without_a_container_id_is_asked_about_by_name(tmp_path, container):
    case = Case(tmp_path)
    case.host(container=container)
    case.register()
    assert case.launches()[0]["container"] is None
    case.look(case.watch())
    assert case.docker.asked()[0][0].endswith(" ralphd-my-run")


def test_a_resumed_launch_is_asked_about_by_name_until_its_id_is_known(case):
    added = case.resume()
    watch = case.watch()
    case.look(watch)
    with case.store.registry() as reg:
        set_container(case.store, reg, case.run, added, "not-a-container-id")
    assert case.launches()[-1]["container"] is None
    with case.store.registry() as reg:
        set_container(case.store, reg, case.run, added, "fedcba987654")
    case.look(watch)
    assert [asked[0].split()[-1] for asked in case.docker.asked()] == [
        "ralphd-my-run", "fedcba987654"]


# -- the run's own label prefix (F.4) -----------------------------------------

FOREIGN = {"RALPHD_LABEL_PREFIX": "foreign"}


def launched_without_an_id(tmp_path: Path, state: str, prefix: str | None) -> Case:
    case = Case(tmp_path, state)
    if prefix is not None:
        case.recorded(prefix)
    case.host(container=None)
    case.record("budget_seeded")
    callbacks_register.register(case.store, case.run, f"tell-{state}",
                                {**case.docker.env(), **FOREIGN})
    return case


def look_with_a_foreign_prefix(case: Case, watch: DockerWatch, after: float = 0.0) -> bool:
    case.clock.passed += after
    return watch.look(case.run, {**case.docker.env(), **FOREIGN})


def asked_names(case: Case) -> list[str]:
    return [asked[0].split()[-1] for asked in case.docker.asked()]


def test_each_state_directory_is_looked_at_under_its_own_runs_prefix_only(tmp_path,
                                                                          monkeypatch):
    monkeypatch.setenv("RALPHD_LABEL_PREFIX", "foreign")
    alpha = launched_without_an_id(tmp_path, "one", "alpha")
    beta = launched_without_an_id(tmp_path, "two", "beta")
    older = launched_without_an_id(tmp_path, "three", None)
    for case, name in [(alpha, "alpha-my-run"), (beta, "beta-my-run"),
                       (older, "ralphd-my-run")]:
        watch = case.watch()
        before = len(asked_names(case))
        assert not look_with_a_foreign_prefix(case, watch)
        assert look_with_a_foreign_prefix(case, watch, after=60)
        assert asked_names(case)[before:] == [name, name]
        assert case.reasons() == ["container_died"]


@pytest.mark.parametrize("damage", ["lost", "invalid"])
def test_a_run_that_lost_its_record_is_not_asked_about_and_its_ending_still_wakes(
        tmp_path, monkeypatch, damage):
    monkeypatch.setenv("RALPHD_LABEL_PREFIX", "foreign")
    case = launched_without_an_id(tmp_path, "one", "alpha")
    if damage == "lost":
        (case.configs / NAMESPACE_FILE).unlink()
    else:
        (case.configs / NAMESPACE_FILE).write_text("{")
    watch = case.watch()
    for after in (0, 60, 60):
        assert not look_with_a_foreign_prefix(case, watch, after=after)
    assert case.docker.asked() == []
    assert not resume_would_wait(case)
    assert case.reasons() == []
    case.record("state", state="succeeded")
    assert case.reasons() == ["succeeded"]


def test_a_recorded_launch_is_asked_about_by_its_id_without_the_record(tmp_path):
    case = Case(tmp_path)
    case.recorded("alpha")
    (case.configs / NAMESPACE_FILE).unlink()
    added = case.resume()
    with case.store.registry() as reg:
        set_container(case.store, reg, case.run, added, CONTAINER)
    case.look(case.watch())
    assert asked_names(case) == [CONTAINER]


# -- the container of an inferred launch ----------------------------------------

def registered_before_the_upgrade(case: Case) -> None:
    """A run file as 0.44.0 left it: an inferred launch, holding what `host.json` named."""
    with case.store.registry() as reg:
        reg.write_run(case.run, {"launches": [
            {"id": "0" * 16, "offset": 0, "container": OTHER, "startedAt": stamp(STARTED)}]})


@pytest.fixture(params=["registered now", "registered before the upgrade"])
def inferred(tmp_path, request):
    case = Case(tmp_path)
    case.names(CONTAINER)
    case.host(container=OTHER)
    case.record("budget_seeded")
    if request.param == "registered now":
        case.register()
        assert case.launches()[0]["container"] == CONTAINER
    else:
        registered_before_the_upgrade(case)
    assert "take" not in case.launches()[0]
    return case


def test_an_inferred_launch_is_watched_by_the_container_namespace_json_names(inferred):
    inferred.find_death()
    assert asked_names(inferred) == [CONTAINER, CONTAINER]


def test_the_container_of_an_open_inferred_launch_follows_namespace_json(inferred):
    watch = inferred.watch()
    inferred.look(watch)
    inferred.names("a" * 64)  # a resume that adds no launch
    inferred.look(watch, after=60)
    assert asked_names(inferred) == [CONTAINER, "a" * 64]


def test_an_inferred_launch_that_namespace_json_names_no_container_for_is_asked_by_name(inferred):
    inferred.names(None)
    inferred.stopped(OTHER)
    inferred.find_death()
    assert asked_names(inferred) == ["ralphd-my-run", "ralphd-my-run"]
    assert inferred.reasons() == ["container_died"]


@pytest.mark.parametrize("named, reason", [(CONTAINER, "stopped"), (OTHER, "container_died")])
@pytest.mark.parametrize("seen_by", ["docker", "resume"])
def test_an_inferred_launchs_death_goes_to_the_container_namespace_json_names(
        inferred, named, reason, seen_by):
    inferred.stopped(named)
    if seen_by == "docker":
        inferred.find_death()
    else:
        inferred.resume()
    assert inferred.reasons() == [reason]


# -- what stays as it is --------------------------------------------------------

def test_a_launch_that_ralphctl_recorded_keeps_its_own_container(case):
    added = case.resume()
    with case.store.registry() as reg:
        set_container(case.store, reg, case.run, added, OTHER)
    case.names("a" * 64)
    case.stopped(OTHER)
    case.find_death()
    assert asked_names(case) == [OTHER, OTHER]
    assert case.launches()[-1]["container"] == OTHER
    assert case.reasons()[-1] == "stopped"


@pytest.mark.parametrize("reason", ["stopped", "container_died"])
def test_an_ending_already_stored_stays_as_it_is(case, reason):
    with case.store.registry() as reg:
        record = case.store.run_file(case.run)
        record["launches"][0]["ending"] = {"reason": reason, "time": stamp(STARTED)}
        record["launches"][0]["container"] = OTHER
        reg.write_run(case.run, record)
    stored = case.launches()
    case.stopped(CONTAINER if reason == "container_died" else OTHER)
    watch = case.watch()
    assert not case.look(watch)
    assert case.resume().ended is None
    assert case.launches()[0] == stored[0]
    assert case.reasons()[0] == reason


@pytest.mark.parametrize("action", ["stop", "abort"])
def test_an_operators_recorded_stop_of_the_container_reads_as_stopped(case, action):
    case.stopped(action=action)
    case.find_death()
    assert case.reasons() == ["stopped"]


def test_a_found_death_is_stored_before_it_is_offered(case):
    watch = case.watch()
    case.look(watch)
    assert "ending" not in case.launches()[0]
    case.look(watch, after=60)
    assert case.launches()[0]["ending"] == {"reason": "container_died",
                                            "time": stamp(case.clock.now())}
    (event,) = [e for e in case.read().events if e.type == "run_ended"]
    assert event.time == stamp(case.clock.now())


# -- the three ways and the one ending ----------------------------------------

@pytest.mark.parametrize("state", ["succeeded", "failed", "aborted", "exhausted"])
def test_the_first_ending_in_the_record_is_the_launchs(case, state):
    case.record("state", state=state)
    case.record("state", state="failed")
    watch = case.watch()
    assert not case.look(watch)
    assert not case.look(watch, after=60)
    assert case.docker.asked() == []  # the record holds the ending
    assert case.reasons() == [state]


def test_a_resume_writes_no_ending_over_one_the_record_holds(case):
    case.record("state", state="exhausted")
    assert case.resume().ended is None
    assert "ending" not in case.launches()[0]
    assert case.reasons() == ["exhausted"]


@pytest.mark.parametrize("stopped, reason", [(False, "container_died"), (True, "stopped")])
def test_a_resume_before_the_first_look_ends_the_launch_it_follows(case, stopped, reason):
    if stopped:
        case.stopped()
    added = case.resume()
    assert added.ended == case.launches()[0]["id"]
    assert case.launches()[0]["ending"] == {"reason": reason, "time": stamp(case.clock.now())}
    assert case.reasons() == [reason]
    assert not case.read().latest_ended


def test_a_resume_between_the_two_looks_leaves_each_launch_its_own_ending(case):
    watch = case.watch()
    assert not case.look(watch)
    case.resume()
    # the first look was at the launch before: the new one needs its own two
    assert not case.look(watch, after=60)
    assert case.reasons() == ["container_died"]
    assert case.look(watch, after=60)
    (first, second) = case.endings()
    assert case.reasons() == ["container_died", "container_died"]
    assert first[1] != second[1]


def test_two_launches_that_write_nothing_each_end_once(case):
    case.resume()
    case.resume()
    first, second, third = case.launches()
    assert first["offset"] < second["offset"] == third["offset"]
    assert len({endings[1] for endings in case.endings()}) == 2
    case.record("state", state="succeeded")  # the latest launch's
    assert case.reasons() == ["container_died", "container_died", "succeeded"]


def test_a_terminal_event_after_a_found_death_is_ignored(case):
    case.find_death()
    before = case.endings()
    delivered = case.read().position
    case.record("state", state="succeeded")
    assert case.endings() == before
    assert case.read(delivered).events == []
    case.resume()
    assert case.endings() == before


def test_a_found_death_keeps_its_id_and_reason_without_docker_and_after_a_stop(case):
    case.find_death()
    (found,) = case.endings()
    case.docker.path.unlink()
    case.stopped()
    again = case.watch()  # as after a restart
    assert not case.look(again)
    assert not case.look(again, after=60)
    assert case.endings() == [found]
    assert found[0] == "container_died"


def test_a_launch_with_a_found_death_is_not_asked_about_again(case):
    case.find_death()
    stored = case.launches()
    case.stopped()  # a `stop` afterwards
    watch = case.watch()
    asked = len(case.docker.asked())
    assert not case.look(watch)
    assert not case.look(watch, after=60)
    assert len(case.docker.asked()) == asked
    assert case.launches() == stored


@pytest.mark.parametrize("meanwhile", ["resumed", "locked", "ended"])
def test_the_death_is_written_only_if_nothing_happened_while_docker_answered(
        case, monkeypatch, meanwhile):
    watch = case.watch()
    assert not case.look(watch)
    held, written = [], []

    def ask(_run, _launch, _env, _limit, started):
        started()
        if meanwhile == "resumed":
            case.resume()
        elif meanwhile == "locked":
            held.append(case.store.launch_lock(case.run))
        else:  # another look found it first
            with case.store.registry() as reg:
                record = case.store.run_file(case.run)
                record["launches"][-1]["ending"] = {"reason": "stopped",
                                                    "time": stamp(STARTED)}
                reg.write_run(case.run, record)
        written.extend(case.launches())
        return cli_main.CONTAINER_EXITED

    monkeypatch.setattr(callbacks_launches, "ask_docker", ask)
    assert not case.look(watch, after=60)
    assert case.launches() == written
    for lock in held:
        lock.release()


# -- adding a launch and taking it back ---------------------------------------

def test_a_failed_docker_run_takes_back_what_the_resume_wrote(case):
    before = case.launches()
    added = case.resume()
    ended = case.endings()
    case.failed_resume(added)
    assert case.launches() == before
    # docker finds the same launch over, with the same id
    case.find_death()
    assert case.endings() == ended


def test_an_ending_that_was_there_before_the_resume_stays(case):
    case.find_death()
    before = case.launches()
    added = case.resume()
    assert added.ended is None
    case.failed_resume(added)
    assert case.launches() == before


def test_the_first_launch_of_a_new_run_is_the_only_one_and_can_be_taken_back(tmp_path):
    case = Case(tmp_path)
    added = case.resume()  # `start`: no host.json yet
    (launch,) = case.launches()
    assert (launch["id"], launch["offset"], added.ended) == (added.launch, 0, None)
    case.failed_resume(added)
    assert case.store.run_file(case.run) is None


def test_a_resume_of_a_run_without_a_run_file_adds_its_earlier_launch(tmp_path):
    case = Case(tmp_path)
    case.names(CONTAINER)
    case.host()
    case.record()
    added = case.resume()
    first, second = case.launches()
    assert (first["container"], first["offset"], second["offset"]) == (CONTAINER, 0, case.size())
    assert added.ended == first["id"]


def test_a_run_file_that_exists_is_left_as_it_is(case):
    before = case.launches()
    case.host(container="fedcba987654", recordOffset=1)
    case.register()
    assert case.launches() == before


# -- the first run file of an existing run ------------------------------------

def test_the_first_run_file_takes_its_start_from_host_json_and_its_container_from_the_record(
        tmp_path):
    case = Case(tmp_path)
    case.names("ABCDEF012345")
    case.record("budget_seeded")
    offset = case.size()
    case.record()
    case.host(recordOffset=offset, container=OTHER)
    case.register()
    (launch,) = case.launches()
    assert launch == {"id": launch["id"], "offset": offset, "container": "ABCDEF012345",
                      "startedAt": stamp(STARTED)}
    assert len(launch["id"]) == 16


@pytest.mark.parametrize("record_offset", [None, -1, "past", "0", True, 1.5])
def test_without_a_usable_record_offset_the_last_budget_seeded_line_begins(tmp_path,
                                                                           record_offset):
    case = Case(tmp_path)
    case.record("budget_seeded")
    case.record("state", state="exhausted")
    last = case.size()
    case.record("budget_seeded")
    case.record()
    case.host(recordOffset=case.size() + 1 if record_offset == "past" else record_offset)
    case.register()
    assert case.launches()[0]["offset"] == last
    assert case.reasons() == []


def test_a_record_without_a_budget_seeded_line_begins_at_zero(tmp_path):
    case = Case(tmp_path)
    case.record("state", state="succeeded")
    case.host(recordOffset=None)
    case.register()
    assert case.launches()[0]["offset"] == 0
    assert case.reasons() == ["succeeded"]


# -- start and resume ---------------------------------------------------------

def host_json(ctl) -> dict:  # noqa: F811
    return json.loads((ctl.registry / "runs" / "my-run" / "host.json").read_text())


@pytest.mark.parametrize("as_json", [False, True])
def test_start_and_resume_note_the_records_size_and_do_not_print_it(
        ctl, tmp_path, monkeypatch, as_json):  # noqa: F811
    callbacks = tmp_path / "callbacks"
    monkeypatch.setenv("RALPHD_CALLBACKS_DIR", str(callbacks))
    flags = ["--json"] if as_json else []
    started = ctl.run(*flags, "start", "--prd", str(ctl.prd), "--llm", "none",
                      "--run-id", "my-run")
    assert started.returncode == 0, started.stderr
    assert host_json(ctl)["recordOffset"] == 0

    directory = ctl.registry / "runs" / "my-run"
    events = directory / "events.jsonl"
    events.write_text('{"id": 1, "type": "state", "state": "exhausted"}\n')
    before = events.stat().st_size
    # a docker whose `run` is followed by the engine's first line at once
    docker = tmp_path / "writing-docker"
    docker.write_text('#!/bin/sh\n[ "$1" = run ] && echo \'{"id": 2, "type": '
                      f'"budget_seeded"}}\' >> "{events}"\nexec "{STUB_DOCKER}" "$@"\n')
    docker.chmod(0o755)
    resumed = ctl.run(*flags, "resume", "my-run", env={"RALPHD_DOCKER": str(docker)})
    assert resumed.returncode == 0, resumed.stderr
    assert events.stat().st_size > before
    assert host_json(ctl)["recordOffset"] == before

    for output in (started.stdout, resumed.stdout):
        assert "recordOffset" not in output
        if as_json:
            assert set(json.loads(output)) >= {"runId", "container", "startedAt"}
        else:
            assert len(output.splitlines()) == 3
    assert not callbacks.exists()  # with no callback, nothing else is new


def test_registering_right_after_a_resume_of_an_exhausted_run_gives_no_ending(
        ctl, tmp_path):  # noqa: F811
    started = ctl.run("start", "--prd", str(ctl.prd), "--llm", "none", "--run-id", "my-run")
    assert started.returncode == 0, started.stderr
    run = Run.at(ctl.registry, "my-run")
    events = ctl.registry / "runs" / "my-run" / "events.jsonl"
    events.write_text('{"id": 1, "type": "budget_seeded"}\n'
                      '{"id": 2, "type": "state", "state": "exhausted"}\n')
    resumed = ctl.run("resume", "my-run", "--iterations", "+5")
    assert resumed.returncode == 0, resumed.stderr

    # before the new engine has written anything
    store = Store(tmp_path / "callbacks")
    with store.registry() as reg:
        record = ensure_run_file(store, reg, run)
    assert record["launches"][0]["offset"] == events.stat().st_size
    reading = read_run(run, Position(), launches=record["launches"])
    assert [event for event in reading.events if event.type == "run_ended"] == []
    assert not reading.latest_ended


# -- a removal and the registration (F.3) -------------------------------------

def test_a_failed_rm_keeps_the_registration_and_a_successful_one_removes_it_last(
        tmp_path, monkeypatch, capsys):
    # no background process is started, and the teardown's one-second wait is not slept
    monkeypatch.setattr(callbacks_process, "start_process", lambda *a, **kw: None)
    monkeypatch.setattr(cli_main, "time", types.SimpleNamespace(
        **{**vars(cli_main.time), "sleep": lambda seconds: None}))
    monkeypatch.setenv("RALPHD_CALLBACKS_DIR", str(tmp_path / "callbacks"))
    store = Store(tmp_path / "callbacks")
    with fake_docker_installed(monkeypatch, tmp_path) as fake:
        ctl = InProcessCtl(tmp_path, capsys, fake)  # noqa: F811
        ctl.keep_containers = True
        run = Run.at(ctl.registry, "my-run")
        directories = [ctl.registry / root / "my-run" for root in ("runs", "configs")]

        def commands() -> list[str]:
            return [r["command"] for r in store.registrations(run)]

        def start(command: str) -> None:
            res = ctl.start("my-run", "--on-event", command)
            assert res.returncode == 0, res.stderr
            (directories[0] / "status.json").write_text('{"state": "succeeded"}')

        start("first")
        launches = store.run_file(run)["launches"]
        fake.add_container("sib", cid="sib", labels={"ralphd.run": "my-run"})
        remove = fake._rm
        monkeypatch.setattr(fake, "_rm", lambda args: ("", 1, "Error: device or resource busy")
                            if args[-1] == "sib" else remove(args))

        failed = ctl.run("rm", "my-run", "--yes", "--force")

        assert failed.returncode == 5, failed.stderr
        assert commands() == ["first"] and store.run_file(run)["launches"] == launches

        monkeypatch.setattr(fake, "_rm", remove)
        left_when_forgotten: list[tuple] = []
        forget = callbacks_register.forget_deleted

        def last(at, gone):
            left_when_forgotten.append((
                [d.exists() for d in directories], [c.id for c in fake.containers], commands()))
            forget(at, gone)

        monkeypatch.setattr(callbacks_register, "forget_deleted", last)

        removed = ctl.run("rm", "my-run", "--yes", "--force")

        assert removed.returncode == 0, removed.stderr
        # everything else was gone by then, the registration was not
        assert left_when_forgotten == [([False, False], [], ["first"])]
        assert commands() == [] and not store.has_run_file(run)

        start("second")
        assert commands() == ["second"]
        [launch] = store.run_file(run)["launches"]
        assert launch["offset"] == 0 and launch["container"] == fake.containers[-1].id
