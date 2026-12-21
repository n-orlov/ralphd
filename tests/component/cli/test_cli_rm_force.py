"""`ralphctl rm --force` -- stop then delete in one command (task 029, #19), and
`rm` on a run whose engine died at startup (v0.43 E.2).

Two tiers:

* an in-process fake docker (tests/docker_boundary.py's `FakeDocker`, which
  answers a missing container the way a daemon does, with a missing-container
  line on stderr) for the precise argv/exit-code contracts: which containers
  get removed, in which order relative to `stop`'s own sequence, and what is
  left untouched on a refusal. The container is in one of four states -- absent,
  exited, running, unknown (a daemon that will not say) -- and each is driven
  for `rm`;
* the real docker daemon (same style as test_cli_docker_integration.py), for
  the actual effect: a started run's job container, sibling, run dir and
  config dir are all gone afterwards -- and none of them is touched when the
  run's recorded state says the job is still working.

The invariant under test is deliberately narrow: `--force` is a shortcut past
a *stale* container, never a way to kill live work (PRD G / issue #19).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import types
import uuid
from pathlib import Path

import pytest

from ralphd.cli import main as cli_main
from tests.conftest import call_ralphctl_in_process
from tests.docker_boundary import DOCKER_NAME, fake_docker_installed

REPO = Path(__file__).parent.parent.parent.parent
DOCKER_SOCK = "/var/run/docker.sock"
IMAGE = "alpine:3"  # tiny stand-in for the job image


class Ctl:
    """The registry layout of a run, and a runner bound to a tmp registry."""

    def __init__(self, tmp: Path, capsys):
        self.tmp = tmp
        self.capsys = capsys
        self.registry = tmp / "registry"
        self.registry.mkdir()

    def run_dir(self, run_id: str) -> Path:
        return self.registry / "runs" / run_id

    def config_dir(self, run_id: str) -> Path:
        return self.registry / "configs" / run_id

    def seed(self, run_id: str, state: str | None = "succeeded",
             status: str | None = None) -> None:
        """A run dir + config dir on disk, as `start` would have left them."""
        rdir = self.run_dir(run_id)
        rdir.mkdir(parents=True)
        (rdir / "iterations").mkdir()
        if status is not None:
            (rdir / "status.json").write_text(status)
        elif state is not None:
            (rdir / "status.json").write_text(json.dumps({"state": state}))
        cdir = self.config_dir(run_id)
        cdir.mkdir(parents=True)
        (cdir / "job.yaml").write_text("iterations: 3\n")


class FakeCtl(Ctl):
    """`ralphctl` in this process over a `FakeDocker`: `exited`, `running`, a
    daemon that refuses (`unknown`) or no container at all (`absent`) are the
    four states the job container `ralphd-<run id>` can be in."""

    def __init__(self, tmp: Path, capsys, fake):
        super().__init__(tmp, capsys)
        self.fake = fake

    def container(self, run_id: str, state: str) -> None:
        name = f"ralphd-{run_id}"
        if state == "exited":
            self.fake.exited.add(name)
        elif state == "running":
            self.fake.live.add(name)
        elif state == "unknown":
            self.fake.inspect_error = ("Cannot connect to the Docker daemon at "
                                       "unix:///var/run/docker.sock. Is the "
                                       "docker daemon running?")
        else:
            assert state == "absent", state

    def run(self, *argv: str, env: dict | None = None) -> subprocess.CompletedProcess:
        full_env = {**os.environ, "RALPHD_DOCKER": DOCKER_NAME,
                    "RALPHD_REGISTRY": str(self.registry), **(env or {})}
        return call_ralphctl_in_process(list(argv), env=full_env, capsys=self.capsys)

    def recorded(self) -> list[list[str]]:
        return [list(a) for a in self.fake.calls]

    def forget_docker(self) -> None:
        self.fake.calls.clear()


@pytest.fixture
def ctl(tmp_path, capsys, monkeypatch):
    # the teardown waits a second for the engine to shut down: no real wait in a test
    monkeypatch.setattr(cli_main, "time", types.SimpleNamespace(
        **{**vars(cli_main.time), "sleep": lambda seconds: None}))
    with fake_docker_installed(monkeypatch, tmp_path) as fake:
        yield FakeCtl(tmp_path, capsys, fake)


def rm_targets(rec: list[list[str]]) -> list[str]:
    return [a[2] for a in rec if a[:2] == ["rm", "-f"]]


def inspects(run_id: str) -> list[list[str]]:
    return [["inspect", "--format", "{{.State.Running}}", f"ralphd-{run_id}"]]


# --------------------------------------------------------------------------
# fake-docker tier: exit codes, docker argv, what survives a refusal
# --------------------------------------------------------------------------
def test_plain_rm_still_refuses_a_leftover_container_and_touches_nothing(ctl):
    """The safe default is unchanged: plain `rm` says `stop` first, exits 5,
    removes no container and deletes neither directory."""
    ctl.seed("tst-plain")
    ctl.container("tst-plain", "exited")
    res = ctl.run("rm", "tst-plain", "--yes")

    assert res.returncode == 5
    assert "container still exists" in res.stderr
    assert "`stop` first" in res.stderr
    assert rm_targets(ctl.recorded()) == []
    assert ctl.run_dir("tst-plain").exists()
    assert ctl.config_dir("tst-plain").exists()


def test_plain_rm_error_now_mentions_the_force_shortcut(ctl):
    """Discoverability: the refusal names the one-command alternative."""
    ctl.seed("tst-hint")
    ctl.container("tst-hint", "exited")
    res = ctl.run("rm", "tst-hint", "--yes")
    assert "rm --force" in res.stderr


def test_rm_force_stops_the_container_then_deletes_everything(ctl):
    """The headline case: a finished run whose container record is still
    around is gone -- container, sibling, run dir, config dir -- in one
    command, where plain `rm` exits 5."""
    ctl.seed("tst-force", state="succeeded")
    ctl.container("tst-force", "exited")
    ctl.fake.listed = ["sib1", "sib2"]
    res = ctl.run("rm", "tst-force", "--yes", "--force")

    assert res.returncode == 0, res.stderr
    rec = ctl.recorded()
    assert ["rm", "-f", "ralphd-tst-force"] in rec
    assert ["ps", "-aq", "--filter", "label=ralphd.run=tst-force"] in rec
    assert ["rm", "-f", "sib1"] in rec
    assert ["rm", "-f", "sib2"] in rec
    # #7 discipline unchanged: host-side reaping filters on the run id ALONE
    assert not any("ralphd.role" in a for argv in rec for a in argv)
    assert not ctl.run_dir("tst-force").exists()
    assert not ctl.config_dir("tst-force").exists()
    assert "removed tst-force" in res.stdout


def test_rm_force_reuses_stops_container_teardown_sequence(ctl):
    """PRD G: `--force` reuses `stop`'s path rather than re-implementing it,
    so the docker calls it makes are `stop`'s, in `stop`'s order."""
    ctl.seed("tst-seq", state="failed")
    ctl.container("tst-seq", "exited")
    ctl.fake.listed = ["sibA"]
    ctl.run("stop", "tst-seq")
    stop_argv = [a for a in ctl.recorded() if a[0] != "inspect"]
    ctl.forget_docker()

    ctl.seed("tst-seq2", state="failed")
    ctl.container("tst-seq2", "exited")
    ctl.run("rm", "tst-seq2", "--yes", "--force")
    rm_argv = [a for a in ctl.recorded() if a[0] != "inspect"]

    # identical modulo the run id the two commands were given
    assert [[x.replace("tst-seq2", "tst-seq") for x in a] for a in rm_argv] \
        == stop_argv


def test_rm_force_refuses_a_running_job_and_touches_nothing(ctl):
    """`--force` is not a kill switch: a job whose recorded state is still
    non-terminal survives untouched, container included."""
    ctl.seed("tst-live", state="running")
    ctl.container("tst-live", "running")
    ctl.fake.listed = ["sib1"]
    res = ctl.run("rm", "tst-live", "--yes", "--force")

    assert res.returncode != 0
    assert res.returncode == 5
    assert "job still running" in res.stderr
    assert "abort" in res.stderr
    assert rm_targets(ctl.recorded()) == []     # no container removed
    assert ctl.recorded() == inspects("tst-live")  # not even a ps
    assert ctl.run_dir("tst-live").exists()
    assert (ctl.run_dir("tst-live") / "status.json").exists()
    assert ctl.config_dir("tst-live").exists()


def test_rm_force_refuses_a_starting_job(ctl):
    ctl.seed("tst-start", state="starting")
    ctl.container("tst-start", "exited")
    res = ctl.run("rm", "tst-start", "--yes", "--force")
    assert res.returncode == 5
    assert "state: starting" in res.stderr
    assert ctl.run_dir("tst-start").exists()


# E.2 replaces `test_rm_force_refuses_when_it_cannot_establish_the_job_is_over`
# (a run with a container record and no/unreadable/unrecognized status.json was
# refused, whatever the container's state). A container that has exited under a
# run with NO status.json is an engine that died at startup, and `--force`
# removes it (the exited-and-absent cases below); every other reading stays a
# refusal, now stated per container state.
@pytest.mark.parametrize("kwargs,container,words", [
    # no status.json at all, a container that is running or that docker cannot show
    ({"state": None}, "running", "job still running"),
    ({"state": None}, "unknown", "cannot tell"),
    # unreadable / malformed status.json, whatever the container is (or is not)
    ({"status": "{ this is not json"}, "exited", "unreadable or malformed"),
    ({"status": "{ this is not json"}, "absent", "unreadable or malformed"),
    ({"status": "{ this is not json"}, "running", "unreadable or malformed"),
    ({"status": "[1, 2]"}, "exited", "unreadable or malformed"),
    # a state this build does not recognize is not permission either
    ({"status": json.dumps({"state": "wat"})}, "exited", "job still running"),
    ({"status": json.dumps({"state": "wat"})}, "running", "job still running"),
    ({"status": json.dumps({"state": "wat"})}, "unknown", "cannot tell"),
])
def test_rm_force_refuses_when_it_cannot_establish_the_job_is_over(
        ctl, kwargs, container, words):
    """Running and unknown containers, and a status.json nobody can read, are
    refused: we cannot establish the job finished, so `--force` declines
    instead of guessing (the `unknown is not zero` rule applied to a
    destructive action)."""
    ctl.seed("tst-mystery", **kwargs)
    ctl.container("tst-mystery", container)
    res = ctl.run("rm", "tst-mystery", "--yes", "--force")
    assert res.returncode == 5
    assert words in res.stderr
    assert rm_targets(ctl.recorded()) == []
    assert ctl.run_dir("tst-mystery").exists()
    assert ctl.config_dir("tst-mystery").exists()


def test_rm_force_refuses_a_status_json_it_cannot_read_as_a_file(ctl):
    """An unreadable status.json (here a directory standing where the file
    belongs) is not a missing one."""
    ctl.seed("tst-unreadable", state=None)
    (ctl.run_dir("tst-unreadable") / "status.json").mkdir()
    res = ctl.run("rm", "tst-unreadable", "--yes", "--force")
    assert res.returncode == 5
    assert "unreadable or malformed" in res.stderr
    assert ctl.run_dir("tst-unreadable").exists()
    assert rm_targets(ctl.recorded()) == []


def test_rm_force_on_a_run_with_no_container_is_plain_rm(ctl):
    """With no container record there is nothing to stop: `--force` neither
    adds a docker removal nor changes the refusal-free plain-rm path (and a
    zombie run dir left saying `running` is still deletable, as before)."""
    ctl.seed("tst-nocont", state="running")
    ctl.fake.listed = ["sib7"]
    res = ctl.run("rm", "tst-nocont", "--yes", "--force")

    assert res.returncode == 0, res.stderr
    rec = ctl.recorded()
    assert ["rm", "-f", "ralphd-tst-nocont"] not in rec
    assert ["rm", "-f", "sib7"] in rec          # siblings still reaped
    assert not ctl.run_dir("tst-nocont").exists()
    assert not ctl.config_dir("tst-nocont").exists()
    assert res.stdout.strip().endswith("removed tst-nocont")


def test_rm_force_unknown_run_exits_3_without_removing_anything(ctl):
    ctl.container("tst-ghost", "exited")
    res = ctl.run("rm", "tst-ghost", "--yes", "--force")
    assert res.returncode == 3
    assert "not found" in res.stderr
    assert rm_targets(ctl.recorded()) == []


# --------------------------------------------------------------------------
# v0.43 E.2: a run whose engine died at startup (no status.json)
# --------------------------------------------------------------------------
def test_rm_force_removes_the_exited_container_then_the_run_when_no_status_json(
        ctl, monkeypatch):
    """Exited container, no status.json: `rm --force` removes the container
    through the shared teardown (siblings reaped too) and only then the run."""
    ctl.seed("tst-dead", state=None)
    ctl.container("tst-dead", "exited")
    ctl.fake.listed = ["sibD"]
    seen = {}
    real_rmtree = shutil.rmtree

    def rmtree(path, *a, **kw):
        seen.setdefault("removed_before_the_run", rm_targets(ctl.recorded()))
        return real_rmtree(path, *a, **kw)

    monkeypatch.setattr(cli_main.shutil, "rmtree", rmtree)
    res = ctl.run("rm", "tst-dead", "--yes", "--force")

    assert res.returncode == 0, res.stderr
    assert seen["removed_before_the_run"] == ["ralphd-tst-dead", "sibD"]
    assert not ctl.run_dir("tst-dead").exists()
    assert not ctl.config_dir("tst-dead").exists()
    assert "stopped and removed tst-dead" in res.stdout


def test_plain_rm_still_refuses_an_exited_container_without_status_json(ctl):
    ctl.seed("tst-dead-plain", state=None)
    ctl.container("tst-dead-plain", "exited")
    res = ctl.run("rm", "tst-dead-plain", "--yes")
    assert res.returncode == 5
    assert "container still exists" in res.stderr
    assert ctl.run_dir("tst-dead-plain").exists()


def test_rm_force_removes_a_run_with_no_status_json_and_an_absent_container(ctl):
    """Absent container (docker said so), no status.json: the run is removed;
    no container removal is attempted, siblings are still reaped."""
    ctl.seed("tst-gone", state=None)
    ctl.fake.listed = ["sibG"]
    res = ctl.run("rm", "tst-gone", "--yes", "--force")
    assert res.returncode == 0, res.stderr
    assert rm_targets(ctl.recorded()) == ["sibG"]
    assert not ctl.run_dir("tst-gone").exists()
    assert not ctl.config_dir("tst-gone").exists()


@pytest.mark.parametrize("state", ["absent", "exited", "running", "unknown"])
def test_rm_asks_about_the_container_the_same_way_in_all_four_states(ctl, state):
    """Each of the four container states, through plain `rm` on a finished
    run: only an absent container is deleted without `--force`; an exited or
    running one says `stop` first, and an unknown one says docker did not
    answer. Nothing is deleted in any refusal."""
    ctl.seed("tst-four", state="succeeded")
    ctl.container("tst-four", state)
    res = ctl.run("rm", "tst-four", "--yes")
    assert ctl.recorded()[0] == inspects("tst-four")[0]
    if state == "absent":
        assert res.returncode == 0, res.stderr
        assert not ctl.run_dir("tst-four").exists()
    else:
        assert res.returncode == 5
        assert ("cannot tell" in res.stderr) == (state == "unknown")
        assert ("container still exists" in res.stderr) == (state != "unknown")
        assert ctl.run_dir("tst-four").exists()
        assert rm_targets(ctl.recorded()) == []


def test_a_daemon_that_refuses_with_the_client_installed_is_unknown_not_absent(ctl):
    """The docker client runs and answers non-zero for a reason other than a
    missing container (here the daemon is unreachable): that is `unknown`, so
    even `rm --force` on a finished run deletes nothing."""
    ctl.seed("tst-refused", state="succeeded")
    ctl.container("tst-refused", "unknown")
    res = ctl.run("rm", "tst-refused", "--yes", "--force")
    assert res.returncode == 5
    assert "cannot tell whether the job container exists" in res.stderr
    assert ctl.run_dir("tst-refused").exists()
    assert ctl.config_dir("tst-refused").exists()
    assert rm_targets(ctl.recorded()) == []


def test_a_malformed_inspect_answer_is_unknown_not_a_container_state(ctl):
    ctl.seed("tst-garbled", state="succeeded")
    ctl.container("tst-garbled", "exited")
    ctl.fake.running_reply = "maybe\n"
    res = ctl.run("rm", "tst-garbled", "--yes", "--force")
    assert res.returncode == 5
    assert "cannot tell whether the job container exists" in res.stderr
    assert ctl.run_dir("tst-garbled").exists()


NON_UTF8_ANSWERS = [
    {"running_reply": b"\xff\xfetrue\n"},
    {"running_reply": b"tr\xc3ue\n"},
    {"inspect_error": b"Error response from daemon: No such object: ralphd-tst-bytes\xff"},
]


@pytest.mark.parametrize("answer", NON_UTF8_ANSWERS)
@pytest.mark.parametrize("state", [None, "succeeded"])
def test_an_inspect_answer_that_is_not_utf8_is_unknown_not_a_traceback(ctl, answer, state):
    """Bytes that are not UTF-8 from `docker inspect`, on stdout or on stderr,
    are a malformed answer: the container is unknown, `rm --force` refuses
    with exit 5 instead of a UnicodeDecodeError traceback, and the run stays."""
    ctl.seed("tst-bytes", state=state)
    ctl.container("tst-bytes", "exited")
    for key, value in answer.items():
        setattr(ctl.fake, key, value)
    res = ctl.run("rm", "tst-bytes", "--yes", "--force")
    assert res.returncode == 5, (res.stdout, res.stderr)
    assert "Traceback" not in res.stderr and "UnicodeDecodeError" not in res.stderr
    assert "cannot tell whether the job container exists" in res.stderr
    assert ctl.run_dir("tst-bytes").exists()
    assert ctl.config_dir("tst-bytes").exists()
    assert rm_targets(ctl.recorded()) == []


def test_sh_decodes_bytes_that_are_not_utf8_instead_of_raising(monkeypatch):
    """`sh` itself reads a child's output as UTF-8 with replacement, the
    line ends translated as text mode would, and still hands text input on."""
    seen = {}

    def run(cmd, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(cmd, 0, b"\xff\xfetrue\r\n", b"warn \xc3\r\n")

    monkeypatch.setattr(cli_main.subprocess, "run", run)
    res = cli_main.sh(["example-tool", "inspect"], input="")
    assert res.stdout == "\ufffd\ufffdtrue\n"
    assert res.stderr == "warn \ufffd\n"
    assert seen["input"] == b"" and seen["capture_output"] is True


# A refusal that merely QUOTES Docker's missing-container phrase (an
# authorization plugin echoing the request, a proxy page) or names some other
# container is not Docker saying this container is missing.
QUOTED_REFUSALS = [
    "Error response from daemon: authorization denied by plugin authz-example: "
    "request quoted 'No such object: ralphd-tst-quoted'",
    "Error response from daemon: No such object: ralphd-tst-quoted\n"
    "Error response from daemon: permission denied",
    "Error response from daemon: No such object: ralphd-someone-else",
    "proxy says: No such container: ralphd-tst-quoted",
]


@pytest.mark.parametrize("stderr", QUOTED_REFUSALS)
@pytest.mark.parametrize("state", [None, "succeeded"])
def test_a_refusal_quoting_the_missing_container_phrase_is_unknown_not_absent(
        ctl, stderr, state):
    ctl.seed("tst-quoted", state=state)
    ctl.fake.inspect_error = stderr
    res = ctl.run("rm", "tst-quoted", "--yes", "--force")
    assert res.returncode == 5, res.stdout
    assert "cannot tell whether the job container exists" in res.stderr
    assert ctl.run_dir("tst-quoted").exists()
    assert ctl.config_dir("tst-quoted").exists()
    assert rm_targets(ctl.recorded()) == []


@pytest.mark.parametrize("stderr", [
    "Error response from daemon: No such object: ralphd-tst-gone",
    "Error: No such object: ralphd-tst-gone",
    "Error: no such object: ralphd-tst-gone",  # what a current docker CLI prints
    "Error response from daemon: No such container: ralphd-tst-gone\n",
    "No such container: ralphd-tst-gone",
])
def test_dockers_own_missing_container_answer_for_this_name_is_absent(ctl, stderr):
    """The forms Docker clients print for a name they have no container by
    are absence: `rm --force` on a run with no status.json removes it."""
    ctl.seed("tst-gone", state=None)
    ctl.fake.inspect_error = stderr
    res = ctl.run("--json", "rm", "tst-gone", "--yes", "--force")
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout) == {"removed": "tst-gone", "stoppedContainer": False}
    assert not ctl.run_dir("tst-gone").exists()
    assert rm_targets(ctl.recorded()) == []


@pytest.mark.parametrize("container", ["absent", "exited", "unknown"])
def test_rm_force_refuses_a_status_json_that_is_not_utf8(ctl, container):
    """Bytes that do not decode are a corrupt status.json, refused with the
    documented exit 5 -- never a traceback, never a deletion."""
    ctl.seed("tst-bytes", state=None)
    (ctl.run_dir("tst-bytes") / "status.json").write_bytes(
        b'\xff\xfe{"state": "succeeded"}')
    ctl.container("tst-bytes", container)
    for argv in (("rm", "tst-bytes", "--yes", "--force"), ("rm", "tst-bytes", "--yes")):
        res = ctl.run(*argv)
        assert res.returncode == 5, res.stderr
        assert "unreadable or malformed" in res.stderr
        assert "Traceback" not in res.stderr
        assert ctl.run_dir("tst-bytes").exists()
        assert ctl.config_dir("tst-bytes").exists()
    assert rm_targets(ctl.recorded()) == []


@pytest.mark.parametrize("state", [None, "succeeded"])
def test_a_failed_container_removal_keeps_the_run(ctl, state):
    """If docker will not remove the container, the run is not removed -- with
    or without a status.json, and the refusal says so (exit 5)."""
    ctl.seed("tst-stuck", state=state)
    ctl.container("tst-stuck", "exited")
    ctl.fake.rm_error = "Error response from daemon: removal of container is already in progress"
    res = ctl.run("rm", "tst-stuck", "--yes", "--force")
    assert res.returncode == 5
    assert "could not remove container ralphd-tst-stuck" in res.stderr
    assert ctl.run_dir("tst-stuck").exists()
    assert ctl.config_dir("tst-stuck").exists()
    assert "removed tst-stuck" not in res.stdout


# --------------------------------------------------------------------------
# task 014 (#56): the `finishing` window -- neither active nor terminal
# --------------------------------------------------------------------------
def test_plain_rm_refuses_a_finishing_run_naming_the_unwind(ctl):
    """A run whose reflect unwind has not yet settled a terminal state is
    neither `TERMINAL_STATES` nor an ordinary `abort`-able live job -- plain
    `rm` must say so specifically (not the generic container-still-exists or
    job-still-running wording), and it must say so BEFORE the container
    check, since the reflecting process is typically still the container."""
    ctl.seed("tst-finishing", state="finishing")
    ctl.container("tst-finishing", "running")
    res = ctl.run("rm", "tst-finishing", "--yes")

    assert res.returncode == 5
    assert "finishing" in res.stderr
    assert "reach a terminal state" in res.stderr
    assert "rm --force" in res.stderr
    assert "container still exists" not in res.stderr
    assert "abort" not in res.stderr
    assert rm_targets(ctl.recorded()) == []
    assert ctl.run_dir("tst-finishing").exists()
    assert ctl.config_dir("tst-finishing").exists()


def test_plain_rm_refuses_a_finishing_run_with_no_container_left(ctl):
    """The refusal is not merely a side-effect of the container check: a run
    dir recording `finishing` with no container record at all (the process
    already exited mid-unwind) must still refuse, or a crashed unwind would
    silently become deletable by plain `rm`."""
    ctl.seed("tst-finish-nocont", state="finishing")
    res = ctl.run("rm", "tst-finish-nocont", "--yes")

    assert res.returncode == 5
    assert "finishing" in res.stderr
    assert rm_targets(ctl.recorded()) == []
    assert ctl.run_dir("tst-finish-nocont").exists()


def test_rm_force_deletes_a_finishing_run_whose_container_has_exited(ctl):
    """`--force`'s terminal-state guard is deliberately widened to accept
    `finishing` (task 013's `ui_server.deletion_refusal` reasoning applied
    here): the verdict is settled even though the terminal state is not yet
    on disk, so a finishing run whose container has stopped is exactly the
    case `--force` exists to let through. (E.2 replaced
    `test_rm_force_deletes_a_finishing_run_with_a_container`, which pinned the
    deletion with the container still RUNNING; that case is now refused, see
    the test below.)"""
    ctl.seed("tst-finish-force", state="finishing")
    ctl.container("tst-finish-force", "exited")
    ctl.fake.listed = ["sibF"]
    res = ctl.run("rm", "tst-finish-force", "--yes", "--force")

    assert res.returncode == 0, res.stderr
    rec = ctl.recorded()
    assert ["rm", "-f", "ralphd-tst-finish-force"] in rec
    assert ["rm", "-f", "sibF"] in rec
    assert not ctl.run_dir("tst-finish-force").exists()
    assert not ctl.config_dir("tst-finish-force").exists()


@pytest.mark.parametrize("state", ["finishing", "exhausted", "timed_out"])
def test_rm_force_refuses_a_held_or_finishing_run_whose_container_is_running(
        ctl, state):
    """E.2: deletion is refused on a running container. A run that is not
    terminal but has no iteration in flight (`finishing`, `exhausted`, the
    legacy `timed_out`) is let through `--force` only once its container has
    stopped; while the engine still runs, nothing is removed or deleted."""
    ctl.seed("tst-held-live", state=state)
    ctl.container("tst-held-live", "running")
    ctl.fake.listed = ["sibH"]
    res = ctl.run("rm", "tst-held-live", "--yes", "--force")

    assert res.returncode == 5
    assert "still running" in res.stderr
    assert f"state: {state}" in res.stderr
    assert rm_targets(ctl.recorded()) == []
    assert ctl.recorded() == inspects("tst-held-live")
    assert ctl.run_dir("tst-held-live").exists()
    assert (ctl.run_dir("tst-held-live") / "status.json").exists()
    assert ctl.config_dir("tst-held-live").exists()


@pytest.mark.parametrize("state", ["succeeded", "failed", "aborted"])
def test_rm_force_still_removes_a_terminal_run_whose_container_is_running(
        ctl, state):
    """E.2 leaves removal of a valid terminal run unchanged: an
    `on_complete: idle` run keeps its container up on purpose after the
    verdict, and `--force` stops it and deletes the run."""
    ctl.seed("tst-idle-done", state=state)
    ctl.container("tst-idle-done", "running")
    res = ctl.run("rm", "tst-idle-done", "--yes", "--force")

    assert res.returncode == 0, res.stderr
    assert ["rm", "-f", "ralphd-tst-idle-done"] in ctl.recorded()
    assert not ctl.run_dir("tst-idle-done").exists()


def test_rm_force_deletes_a_finishing_run_with_no_container(ctl):
    ctl.seed("tst-finish-force2", state="finishing")
    res = ctl.run("rm", "tst-finish-force2", "--yes", "--force")

    assert res.returncode == 0, res.stderr
    assert not ctl.run_dir("tst-finish-force2").exists()
    assert not ctl.config_dir("tst-finish-force2").exists()


def test_rm_reaps_labeled_siblings(ctl):
    """Moved here from test_cli_docker.py (the stub there answers an absent
    container with a silent exit 1, which `rm` no longer reads as absence):
    plain `rm` of a finished run with no container still reaps the run's
    labeled siblings, host-side, by run id alone."""
    ctl.seed("tst-rm", state="succeeded")
    ctl.fake.listed = ["sib9"]
    res = ctl.run("rm", "tst-rm", "--yes")
    assert res.returncode == 0, res.stderr
    rec = ctl.recorded()
    assert ["ps", "-aq", "--filter", "label=ralphd.run=tst-rm"] in rec
    assert ["rm", "-f", "sib9"] in rec
    assert not any("ralphd.role" in a for argv in rec for a in argv)
    assert not ctl.run_dir("tst-rm").exists()


def test_rm_json_reports_whether_a_container_was_stopped(ctl):
    ctl.seed("tst-json", state="aborted")
    ctl.container("tst-json", "exited")
    res = ctl.run("--json", "rm", "tst-json", "--yes", "--force")
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout) == {"removed": "tst-json",
                                      "stoppedContainer": True}

    ctl.seed("tst-json2", state="succeeded")
    res = ctl.run("--json", "rm", "tst-json2", "--yes")
    assert json.loads(res.stdout) == {"removed": "tst-json2",
                                      "stoppedContainer": False}


def test_the_strict_stub_docker_answers_an_absent_container_as_docker_does(monkeypatch):
    """E.2's strict reading calls a container absent only on Docker's own
    missing-object answer. The browser lane's hub deletes a run through a
    recording stub docker, and the launch stub's empty-stderr failure reads as
    undecided there (extended build 43, browser-ext-01: the hub answered 409
    DELETE_REFUSED_CONTAINER_UNKNOWN and the row stayed). `docker_strict` is
    that stub answering a name it does not hold in Docker's words, so the same
    question through `container_state` is ABSENT; the launch stub, byte-pinned,
    stays undecided -- the strict rule itself is unchanged."""
    stubs = REPO / "tests" / "stub-docker"
    monkeypatch.setattr(cli_main, "DOCKER", str(stubs / "docker_strict"))
    assert cli_main.container_state("gone-run") == cli_main.CONTAINER_ABSENT
    monkeypatch.setattr(cli_main, "DOCKER", str(stubs / "docker"))
    assert cli_main.container_state("gone-run") == cli_main.CONTAINER_LIVENESS_UNKNOWN


def test_rm_force_is_advertised_in_help(ctl):
    res = ctl.run("rm", "--help")
    assert "--force" in res.stdout
    assert res.returncode == 0


# --------------------------------------------------------------------------
# real-daemon tier: the actual effect on real containers
# --------------------------------------------------------------------------
def _docker_available() -> bool:
    if not shutil.which("docker") or not Path(DOCKER_SOCK).is_socket():
        return False
    return subprocess.run(["docker", "version"], capture_output=True).returncode == 0


def docker(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *argv], capture_output=True, text=True,
                          timeout=120)


class RealCtl(Ctl):
    """Same runner, real docker daemon (RALPHD_DOCKER unset)."""

    def __init__(self, tmp: Path, capsys):
        super().__init__(tmp, capsys)
        self.prd = tmp / "prd.md"
        self.prd.write_text("# rm --force PRD\n\nDo the thing.\n")
        self.cleanup: list[str] = []

    def run(self, *argv: str, env: dict | None = None) -> subprocess.CompletedProcess:
        full_env = {**os.environ, "RALPHD_REGISTRY": str(self.registry),
                    **(env or {})}
        full_env.pop("RALPHD_DOCKER", None)
        return call_ralphctl_in_process(list(argv), env=full_env, capsys=self.capsys)

    def start(self, run_id: str, *extra: str) -> subprocess.CompletedProcess:
        self.cleanup.append(f"ralphd-{run_id}")
        return self.run("start", "--prd", str(self.prd), "--llm", "none",
                        "--run-id", run_id, "--image", IMAGE, *extra)

    def record_state(self, run_id: str, state: str) -> None:
        (self.run_dir(run_id) / "status.json").write_text(
            json.dumps({"state": state, "schemaVersion": 1}))


@pytest.fixture
def real_ctl(tmp_path, capsys):
    c = RealCtl(tmp_path, capsys)
    yield c
    for name in c.cleanup:
        docker("rm", "-f", name)


real_docker = pytest.mark.skipif(not _docker_available(),
                                 reason="real docker daemon not available")


def rid(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


@real_docker
def test_real_rm_force_leaves_no_container_run_dir_or_config_dir(real_ctl):
    run_id = rid("itg-rmf")
    assert real_ctl.start(run_id).returncode == 0
    sib = f"sib-{run_id}"
    real_ctl.cleanup.append(sib)
    res = docker("run", "-d", "--name", sib, "--label", f"ralphd.run={run_id}",
                 "busybox:stable", "sleep", "300")
    assert res.returncode == 0, res.stderr
    real_ctl.record_state(run_id, "succeeded")

    # plain rm refuses while the container record is there
    res = real_ctl.run("rm", run_id, "--yes")
    assert res.returncode == 5, res.stdout
    assert docker("inspect", f"ralphd-{run_id}").returncode == 0

    res = real_ctl.run("rm", run_id, "--yes", "--force")
    assert res.returncode == 0, res.stderr
    assert docker("inspect", f"ralphd-{run_id}").returncode != 0
    assert docker("inspect", sib).returncode != 0
    assert not real_ctl.run_dir(run_id).exists()
    assert not real_ctl.config_dir(run_id).exists()


@real_docker
def test_real_rm_force_on_a_working_job_touches_nothing(real_ctl):
    run_id = rid("itg-rmlive")
    assert real_ctl.start(run_id).returncode == 0
    real_ctl.record_state(run_id, "running")

    res = real_ctl.run("rm", run_id, "--yes", "--force")
    assert res.returncode == 5, res.stdout
    assert "job still running" in res.stderr
    assert docker("inspect", f"ralphd-{run_id}").returncode == 0
    assert real_ctl.run_dir(run_id).exists()
    assert real_ctl.config_dir(run_id).exists()
