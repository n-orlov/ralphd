"""What a command removes and what it leaves among a job's containers once they carry labels (PRD
A.5): for a user who sets nothing no command removes a container it leaves alone without them, a
reap skips `<prefix>.reap=no`, and what is left is shown.

The siblings are `full`, `bare` and `role` of `tests.docker_boundary.add_siblings`: labelled by their
caller in full, not at all, and with the role only. Their labels are those the caller gave (no proxy)
or those the proxy hands on under the run's `docker_reap`."""

from __future__ import annotations

import json
import types

import pytest

from ralphd.cli import main as cli
from tests.docker_boundary import (
    REAP_CASES,
    InProcessCtl,
    add_job_container,
    add_siblings,
    fake_docker_installed,
)
from tests.hub_inprocess import seed_run

RUN = "r1"
NAME = f"ralphd-{RUN}"
IMAGE = "ralphd:test"
# A user who sets nothing: the siblings as they were before the proxy, and under `caller`.
DEFAULTS = pytest.mark.parametrize("reap", [None, "caller"], ids=["no proxy", "caller"])
DAEMON_DOWN = "Cannot connect to the Docker daemon. Is the docker daemon running?"


def _no_engine(*args, **kwargs):
    raise SystemExit(4)  # as `api` ends when nothing answers on the run's port


@pytest.fixture
def ctl(tmp_path, monkeypatch, capsys):
    # the teardown waits a second for the engine to shut down: no real wait in a test
    monkeypatch.setattr(cli, "time", types.SimpleNamespace(**{**vars(cli.time), "sleep": lambda seconds: None}))
    with fake_docker_installed(monkeypatch, tmp_path) as fake:
        runner = InProcessCtl(tmp_path, capsys, fake)
        runner.keep_containers = True
        monkeypatch.setattr(cli, "api", _no_engine)
        yield runner


def _ended(ctl, *, job: bool = True) -> str | None:
    """A run that succeeded, with its exited job container unless `job` is False; its id."""
    seed_run(ctl.registry, RUN)
    return add_job_container(ctl.fake, ctl.registry, RUN).id if job else None


def _started(ctl, state: str) -> str:
    """A run `start` made, now recorded `state` with its job container exited; the container's id."""
    res = ctl.start(RUN, "--auto-resume", "--image", IMAGE)
    assert res.returncode == 0, res.stderr
    (ctl.registry / "runs" / RUN / "status.json").write_text(
        json.dumps({"runId": RUN, "state": state, "schemaVersion": 1, "iterationsUsed": 3}))
    job = ctl.fake.named(NAME)
    job.state = "exited"
    return job.id


def _held(ctl) -> set[str]:
    return {c.id for c in ctl.fake.containers}


def _did(ctl, *argv: str, code: int = 0) -> tuple[set[str], set[str], object]:
    """Run `argv`: the ids it removed, the ids that remain of those there before, and its result."""
    before = _held(ctl)
    res = ctl.run(*argv)
    assert res.returncode == code, (res.stdout, res.stderr)
    return before - _held(ctl), before & _held(ctl), res


# ---------------------------------------------------------------- each command, for a user who sets nothing

@DEFAULTS
@pytest.mark.parametrize("job", [True, False], ids=["job container", "no job container"])
def test_rm_removes_the_sibling_labelled_in_full_only(ctl, reap, job):
    cid = _ended(ctl, job=job)
    add_siblings(ctl.fake, RUN, reap)

    removed, remaining, _ = _did(ctl, "rm", RUN, "--yes", "--force")

    assert removed == {"full", cid} - {None}
    assert remaining == {"bare", "role"}


@DEFAULTS
def test_stop_removes_the_sibling_labelled_in_full_only(ctl, reap):
    cid = _ended(ctl)
    add_siblings(ctl.fake, RUN, reap)

    removed, remaining, _ = _did(ctl, "stop", RUN)

    assert removed == {"full", cid}
    assert remaining == {"bare", "role"}


@DEFAULTS
def test_resume_replaces_the_job_container_and_removes_no_sibling(ctl, reap):
    cid = _started(ctl, "failed")
    add_siblings(ctl.fake, RUN, reap)

    removed, remaining, _ = _did(ctl, "resume", RUN, "--iterations", "+5")

    assert removed == {cid}
    assert remaining == {"full", "bare", "role"}
    assert ctl.fake.named(NAME).id != cid


@DEFAULTS
def test_doctor_removes_no_container(ctl, reap):
    cid = _ended(ctl)
    add_siblings(ctl.fake, RUN, reap)

    res = ctl.run("--json", "doctor")

    assert _held(ctl) == {cid, "full", "bare", "role"}
    assert ctl.of("rm") == []
    assert json.loads(res.stdout)["strayContainers"] == []


@DEFAULTS
def test_doctor_fix_replaces_the_job_container_and_removes_no_sibling(ctl, reap):
    cid = _started(ctl, "running")
    add_siblings(ctl.fake, RUN, reap)
    before = _held(ctl)

    res = ctl.run("--json", "doctor", "--fix")

    assert json.loads(res.stdout)["autoResume"]["resumed"] == [RUN], (res.stdout, res.stderr)
    assert before - _held(ctl) == {cid}
    assert before & _held(ctl) == {"full", "bare", "role"}


@DEFAULTS
def test_status_removes_no_container(ctl, reap):
    cid = _ended(ctl)
    add_siblings(ctl.fake, RUN, reap)

    removed, remaining, _ = _did(ctl, "status", RUN)

    assert removed == set()
    assert remaining == {cid, "full", "bare", "role"}


@DEFAULTS
def test_repair_removes_no_container(ctl, reap):
    cid = _ended(ctl)
    add_siblings(ctl.fake, RUN, reap)

    removed, remaining, _ = _did(ctl, "repair", RUN, "--set-state", "aborted")

    assert removed == set()
    assert remaining == {cid, "full", "bare", "role"}


# ---------------------------------------------------------------- the reaping commands under each docker_reap

COMMANDS = {"rm": ("rm", RUN, "--yes", "--force"), "stop": ("stop", RUN)}


@pytest.mark.parametrize("case", REAP_CASES)
@pytest.mark.parametrize("command", COMMANDS)
def test_a_reap_takes_what_the_labels_of_each_docker_reap_leave_it(ctl, command, case):
    reap, extra, taken = REAP_CASES[case]
    cid = _ended(ctl)
    siblings = add_siblings(ctl.fake, RUN, reap, extra=extra)

    removed, remaining, _ = _did(ctl, *COMMANDS[command])

    assert removed == taken | {cid}
    assert remaining == siblings - taken


@pytest.mark.parametrize("command", COMMANDS)
def test_a_listing_that_fails_removes_nothing(ctl, command):
    cid = _ended(ctl)
    add_siblings(ctl.fake, RUN, "all")
    ctl.fake.ps_error = DAEMON_DOWN

    removed, remaining, res = _did(ctl, *COMMANDS[command], code=5)

    assert removed == set()
    assert remaining == {cid, "full", "bare", "role"}
    assert "cannot list the containers" in res.stderr
    assert (ctl.registry / "runs" / RUN).exists()


def test_a_reap_whose_own_listing_fails_removes_no_sibling_and_keeps_the_run(ctl, monkeypatch):
    _ended(ctl, job=False)
    add_siblings(ctl.fake, RUN, "all")
    listing, asked = ctl.fake._ps, []

    def ps(args):
        asked.append(args)
        return listing(args) if len(asked) == 1 else ("", 1, DAEMON_DOWN)

    monkeypatch.setattr(ctl.fake, "_ps", ps)

    removed, remaining, res = _did(ctl, *COMMANDS["rm"], code=5)

    assert removed == set()
    assert remaining == {"full", "bare", "role"}
    assert "cannot list the run's containers" in res.stderr
    assert (ctl.registry / "runs" / RUN).exists()


# ---------------------------------------------------------------- what is left is shown

def _status(ctl) -> tuple[dict, str]:
    doc = ctl.run("--json", "status", RUN)
    text = ctl.run("status", RUN)
    assert doc.returncode == text.returncode == 0, (doc.stderr, text.stderr)
    return json.loads(doc.stdout), text.stdout


def _lines(text: str, head: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith(head)]


def test_status_counts_what_a_reap_would_take_and_the_rest_apart(ctl):
    _ended(ctl)
    add_siblings(ctl.fake, RUN, "caller")

    doc, text = _status(ctl)

    assert (doc["liveSiblings"], doc["liveKept"]) == (1, 2)
    (warning,) = _lines(text, "warning:")
    assert "1 container(s) labelled ralphd.run=r1" in warning
    (kept,) = _lines(text, "kept:")
    assert "2 running container(s)" in kept and "ralphd.reap=no" in kept


@pytest.mark.parametrize("reap,takes,kept", [(None, 1, 0), ("all", 3, 0), ("all-but-kept", 0, 3)],
                         ids=["no proxy", "all", "all kept"])
def test_status_has_live_kept_only_when_a_container_is_kept(ctl, reap, takes, kept):
    _ended(ctl)
    add_siblings(ctl.fake, RUN, reap, extra={"ralphd.keep": "1"} if reap == "all-but-kept" else None)

    doc, text = _status(ctl)

    assert doc["liveSiblings"] == takes
    assert doc.get("liveKept") == (kept or None) and ("liveKept" in doc) == bool(kept)
    assert bool(_lines(text, "warning:")) == bool(takes)
    assert bool(_lines(text, "kept:")) == bool(kept)


def test_status_counts_running_containers_only(ctl):
    _ended(ctl)
    add_siblings(ctl.fake, RUN, "caller")
    for c in ctl.fake.containers:
        c.state = "exited"

    doc, _ = _status(ctl)

    assert doc["liveSiblings"] == 0 and "liveKept" not in doc


def test_status_of_a_listing_that_fails_counts_neither(ctl):
    _ended(ctl)
    add_siblings(ctl.fake, RUN, "caller")
    ctl.fake.ps_error = DAEMON_DOWN

    doc, _ = _status(ctl)

    assert doc["liveSiblings"] is None and "liveKept" not in doc


@pytest.mark.parametrize("job", [True, False], ids=["job container", "no job container"])
def test_rm_names_the_containers_it_leaves(ctl, job):
    _ended(ctl, job=job)
    add_siblings(ctl.fake, RUN, "caller")

    res = ctl.run("rm", RUN, "--yes", "--force")

    assert res.returncode == 0, res.stderr
    assert sorted(_lines(res.stdout, "left container")) == [
        "left container bare (bare): labelled ralphd.reap=no",
        "left container role (role): labelled ralphd.reap=no"]


def test_rm_json_names_the_containers_it_leaves(ctl):
    _ended(ctl)
    add_siblings(ctl.fake, RUN, "caller")

    res = ctl.run("--json", "rm", RUN, "--yes", "--force")

    doc = json.loads(res.stdout)
    assert sorted(doc.pop("keptContainers"), key=lambda c: c["id"]) == [
        {"id": "bare", "name": "bare"}, {"id": "role", "name": "role"}]
    assert doc == {"removed": RUN, "stoppedContainer": True}


def test_rm_that_leaves_nothing_names_nothing(ctl):
    _ended(ctl)
    add_siblings(ctl.fake, RUN, "all")

    res = ctl.run("--json", "rm", RUN, "--yes", "--force")

    assert json.loads(res.stdout) == {"removed": RUN, "stoppedContainer": True}


def _doctor(ctl) -> tuple[dict, str, int]:
    doc = ctl.run("--json", "doctor")
    text = ctl.run("doctor")
    assert doc.returncode == text.returncode, (doc.stderr, text.stderr)
    return json.loads(doc.stdout), text.stdout, doc.returncode


def test_doctor_lists_kept_containers_of_removed_runs_as_information_only(ctl):
    clean, _, clean_code = _doctor(ctl)
    add_siblings(ctl.fake, "gone", "caller", extra={"ralphd.reap": "no"})
    ctl.fake.containers[:] = [c for c in ctl.fake.containers if c.id != "full"]

    doc, text, code = _doctor(ctl)

    assert sorted(doc["keptContainers"], key=lambda c: c["id"]) == [
        {"id": "bare", "runId": "gone"}, {"id": "role", "runId": "gone"}]
    assert doc["strayContainers"] == []
    assert (doc["ok"], doc["checks"], code) == (clean["ok"], clean["checks"], clean_code)
    assert "keptContainers" not in clean
    assert "ralphd.run containers of removed runs that no reap removes (labelled ralphd.reap=no):" in text
    assert "bare  ralphd.run=gone" in text and "role  ralphd.run=gone" in text
    assert "stray" not in text and "docker rm" not in text
    assert ctl.of("rm") == []


def test_doctor_lists_a_stray_a_reap_would_take_apart_from_the_kept(ctl):
    add_siblings(ctl.fake, "gone", "caller")
    ctl.fake.containers[:] = [c for c in ctl.fake.containers if c.id != "role"]

    doc, text, _ = _doctor(ctl)

    assert doc["strayContainers"] == [{"id": "full", "runId": "gone"}]
    assert doc["keptContainers"] == [{"id": "bare", "runId": "gone"}]
    stray, _, kept = text.partition("containers of removed runs that no reap removes")
    assert "full  ralphd.run=gone" in stray and "bare" not in stray and "docker rm -f <id>" in stray
    assert "bare  ralphd.run=gone" in kept and "full" not in kept and "docker rm" not in kept


def test_doctor_lists_no_container_for_lacking_a_label(ctl):
    add_siblings(ctl.fake, "gone")  # no proxy: `bare` and `role` carry no run label
    ctl.fake.add_container("unrelated")
    ctl.fake.add_container("unmarked", labels={"ralphd.reap": "no"})

    doc, text, _ = _doctor(ctl)

    assert doc["strayContainers"] == [{"id": "full", "runId": "gone"}]
    assert "keptContainers" not in doc
    for name in ("bare", "role", "unrelated", "unmarked"):
        assert f"{name}  ralphd.run" not in text
