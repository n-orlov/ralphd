"""F.3's order of a removal (the check, the teardown or the reap, the run and config directories,
the callbacks last), the owner check of every `job`-role container before a reap by label, the
retry after a taken port, and `start` over a name that is held. The hub's delete is in
`tests/component/hub/test_hub_delete.py`."""

from __future__ import annotations

import shutil
import types

import pytest

from ralphd.cli import main as cli
from tests.docker_boundary import InProcessCtl, add_job_container, fake_docker_installed, job_container_id
from tests.hub_inprocess import seed_run

RUN = "r1"
NAME = f"ralphd-{RUN}"
CID = job_container_id(NAME)
TAKEN = "Error response from daemon: Bind for 127.0.0.1 failed: port is already allocated"


@pytest.fixture
def ctl(tmp_path, monkeypatch, capsys):
    # the teardown waits a second for the engine to shut down: no real wait in a test
    monkeypatch.setattr(cli, "time", types.SimpleNamespace(**{**vars(cli.time), "sleep": lambda seconds: None}))
    with fake_docker_installed(monkeypatch, tmp_path) as fake:
        runner = InProcessCtl(tmp_path, capsys, fake)
        runner.keep_containers = True
        yield runner


def _seed(ctl, *, job: bool = True) -> None:
    """A finished run with two siblings and, unless it is gone already, its exited job container."""
    seed_run(ctl.registry, RUN)
    if job:
        add_job_container(ctl.fake, ctl.registry, RUN)
    for name in ("sib1", "sib2"):
        ctl.fake.add_container(name, cid=name, labels={"ralphd.run": RUN, "ralphd.role": "sibling"})


def _kept(ctl) -> bool:
    directories = [(ctl.registry / root / RUN).is_dir() for root in ("runs", "configs")]
    assert len(set(directories)) == 1, directories
    return directories[0]


def _held(ctl) -> list[str]:
    return [c.id for c in ctl.fake.containers]


def _steps(ctl, monkeypatch) -> list[tuple]:
    """Every step of a removal, in the order it was taken."""
    steps: list[tuple] = []
    answer, rmtree = ctl.fake._answer, shutil.rmtree

    def docker(argv):
        steps.append((argv[0], argv[-1] if argv[0] in ("inspect", "rm") else None))
        return answer(argv)

    def remove(path, *args, **kwargs):
        if str(path).startswith(str(ctl.registry)):
            steps.append(("rmtree", path.parent.name))
        return rmtree(path, *args, **kwargs)

    monkeypatch.setattr(ctl.fake, "_answer", docker)
    monkeypatch.setattr(cli, "shutil", types.SimpleNamespace(**{**vars(shutil), "rmtree": remove}))
    monkeypatch.setattr(cli, "api", lambda run_id, method, path, *a, **kw: steps.append(("api", path)))
    monkeypatch.setattr(cli, "_forget_callbacks", lambda run_id: steps.append(("callbacks", run_id)))
    return steps


CHECK = [("inspect", NAME), ("ps", None)]
REAP = [("ps", None), ("rm", "sib2"), ("rm", "sib1")]
END = [("rmtree", "runs"), ("rmtree", "configs"), ("callbacks", RUN)]


def test_rm_goes_check_reap_directories_callbacks(ctl, monkeypatch):
    _seed(ctl, job=False)
    steps = _steps(ctl, monkeypatch)

    res = ctl.run("rm", RUN, "--yes")

    assert res.returncode == 0, res.stderr
    assert steps == CHECK + REAP + END
    assert _held(ctl) == []


def test_rm_force_goes_check_teardown_directories_callbacks(ctl, monkeypatch):
    _seed(ctl)
    steps = _steps(ctl, monkeypatch)

    res = ctl.run("rm", RUN, "--yes", "--force")

    assert res.returncode == 0, res.stderr
    assert steps == CHECK + [("api", "/shutdown"), ("rm", CID)] + REAP + END


# ---------------------------------------------------------------- a removal that fails part way

COMMANDS = {"rm": (("rm", RUN, "--yes"), False), "rm-force": (("rm", RUN, "--yes", "--force"), True)}


def _fail_removal_of(ctl, monkeypatch, ref: str, message: str) -> None:
    remove = ctl.fake._rm
    monkeypatch.setattr(ctl.fake, "_rm", lambda args: ("", 1, message) if args[-1] == ref else remove(args))


def _fail_listing_after(ctl, monkeypatch, good: int) -> None:
    listing, asked = ctl.fake._ps, []

    def ps(args):
        asked.append(args)
        return listing(args) if len(asked) <= good else ("", 1, "daemon is restarting")

    monkeypatch.setattr(ctl.fake, "_ps", ps)


def _stopped_part_way(ctl, monkeypatch, argv) -> str:
    steps = _steps(ctl, monkeypatch)

    res = ctl.run(*argv)

    assert res.returncode == 5, (res.stdout, res.stderr)
    assert "was not deleted" in res.stderr
    assert not [s for s in steps if s[0] in ("rmtree", "callbacks")], steps
    assert _kept(ctl)
    return res.stderr


@pytest.mark.parametrize("command", COMMANDS)
def test_a_sibling_docker_will_not_remove_keeps_the_directories_and_callbacks(ctl, monkeypatch, command):
    argv, job = COMMANDS[command]
    _seed(ctl, job=job)
    _fail_removal_of(ctl, monkeypatch, "sib2", "Error response from daemon: device or resource busy")

    stderr = _stopped_part_way(ctl, monkeypatch, argv)

    assert "sib2" in stderr and "device or resource busy" in stderr
    assert _held(ctl) == ["sib2"]        # what it removed stays removed


@pytest.mark.parametrize("command", COMMANDS)
def test_a_listing_docker_refuses_at_the_reap_keeps_the_directories_and_callbacks(ctl, monkeypatch, command):
    argv, job = COMMANDS[command]
    _seed(ctl, job=job)
    _fail_listing_after(ctl, monkeypatch, 1)

    assert "daemon is restarting" in _stopped_part_way(ctl, monkeypatch, argv)
    assert _held(ctl) == ["sib1", "sib2"]


def test_a_job_container_docker_will_not_remove_stops_before_the_reap(ctl, monkeypatch):
    _seed(ctl)
    _fail_removal_of(ctl, monkeypatch, CID, "Error response from daemon: removal already in progress")

    assert f"could not remove container {NAME}" in _stopped_part_way(ctl, monkeypatch, COMMANDS["rm-force"][0])
    assert _held(ctl) == [CID, "sib1", "sib2"]


def test_a_sibling_that_is_already_gone_is_no_failure(ctl, monkeypatch):
    _seed(ctl, job=False)
    _fail_removal_of(ctl, monkeypatch, "sib2", "Error response from daemon: No such container: sib2")

    res = ctl.run("rm", RUN, "--yes")

    assert res.returncode == 0, res.stderr
    assert not _kept(ctl)


@pytest.mark.parametrize("flags", [(), ("--force",)], ids=["stop", "stop-force"])
def test_stop_goes_on_when_the_reap_fails_part_way(ctl, monkeypatch, flags):
    _seed(ctl)
    _fail_removal_of(ctl, monkeypatch, "sib2", "Error response from daemon: device or resource busy")

    res = ctl.run("stop", RUN, *flags)

    assert res.returncode == 0, res.stderr
    assert _held(ctl) == ["sib2"] and _kept(ctl)


# ---------------------------------------------------------------- the check before a reap by label

REAPERS = {
    "stop": ("stop", RUN),
    "stop-force": ("stop", RUN, "--force"),
    "rm": ("rm", RUN, "--yes"),
    "rm-force": ("rm", RUN, "--yes", "--force"),
}


def _job_role(ctl, *, bind: str | None = None, **labels):
    """Another container with this run's label and the role `job`."""
    binds = [] if bind is None else [f"{bind}:/run/ralphd"]
    return ctl.fake.add_container(
        "nested", cid="nested", binds=binds,
        labels={"ralphd.run": RUN, "ralphd.role": "job",
                **{f"ralphd.{key}": value for key, value in labels.items()}})


def _refused(ctl, monkeypatch, argv) -> str:
    """Run `argv`, which must refuse before any engine call, write or removal."""
    engine: list[str] = []
    monkeypatch.setattr(cli, "api", lambda run_id, method, path, *a, **kw: engine.append(path))
    before = {str(p): p.read_text() for p in ctl.registry.rglob("*") if p.is_file()}
    held = _held(ctl)
    ctl.forget()

    res = ctl.run(*argv)

    assert res.returncode == 5, (res.stdout, res.stderr)
    assert engine == []
    assert {str(p): p.read_text() for p in ctl.registry.rglob("*") if p.is_file()} == before
    assert _held(ctl) == held
    assert not [a for a in ctl.recorded() if a[0] == "rm"]
    return res.stderr


@pytest.mark.parametrize("bind", [None, "/elsewhere/runs/r1"], ids=["no bind", "another registry"])
@pytest.mark.parametrize("command", REAPERS)
def test_a_job_role_container_that_fails_the_check_refuses_the_whole_command(ctl, monkeypatch, command, bind):
    _seed(ctl, job=command != "rm")
    _job_role(ctl, bind=bind)

    stderr = _refused(ctl, monkeypatch, REAPERS[command])

    assert "has the role job" in stderr and "docker rm -f nested" in stderr


@pytest.mark.parametrize("command", REAPERS)
def test_a_kept_job_role_container_is_left_out_and_does_not_block(ctl, command):
    _seed(ctl, job=command != "rm")
    _job_role(ctl, reap="no")
    ctl.fake.add_container("kept", cid="kept", labels={"ralphd.run": RUN, "ralphd.reap": "no"})

    res = ctl.run(*REAPERS[command])

    assert res.returncode == 0, res.stderr
    assert _held(ctl) == ["nested", "kept"]
    assert not [a for a in ctl.recorded() if a[0] == "inspect" and a[-1] == "nested"]


@pytest.mark.parametrize("command", REAPERS)
def test_a_job_role_container_that_passes_the_check_is_reaped(ctl, command):
    _seed(ctl, job=command != "rm")
    _job_role(ctl, bind=f"{ctl.registry}/runs/{RUN}")

    res = ctl.run(*REAPERS[command])

    assert res.returncode == 0, res.stderr
    assert _held(ctl) == []


@pytest.mark.parametrize("command", REAPERS)
def test_a_listing_docker_refuses_refuses_the_command(ctl, monkeypatch, command):
    _seed(ctl, job=command != "rm")
    ctl.fake.ps_error = "permission denied"

    assert "cannot list the containers of run r1" in _refused(ctl, monkeypatch, REAPERS[command])


def test_a_job_role_container_docker_will_not_inspect_refuses(ctl, monkeypatch):
    _seed(ctl, job=False)
    _job_role(ctl)
    inspect = ctl.fake._inspect
    monkeypatch.setattr(ctl.fake, "_inspect",
                        lambda args: ("", 1, "permission denied") if args[-1] == "nested" else inspect(args))

    assert "docker did not answer" in _refused(ctl, monkeypatch, REAPERS["rm"])


@pytest.mark.parametrize("bind", [None, "/elsewhere/runs/r1"], ids=["no bind", "another registry"])
@pytest.mark.parametrize("command", REAPERS)
def test_a_job_role_container_that_appears_after_the_check_refuses_the_whole_reap(
        ctl, monkeypatch, command, bind):
    _seed(ctl, job=command != "rm")
    listing, asked = ctl.fake._ps, []

    def ps(args):
        asked.append(args)
        if len(asked) == 2:
            # listed after the siblings and between them: its place must not matter
            ctl.fake.containers.insert(-1, _appeared(ctl, bind))
        return listing(args)

    monkeypatch.setattr(ctl.fake, "_ps", ps)
    steps = _steps(ctl, monkeypatch)

    res = ctl.run(*REAPERS[command])

    assert res.returncode == 5, (res.stdout, res.stderr)
    assert "has the role job" in res.stderr and "docker rm -f nested" in res.stderr
    assert sorted(_held(ctl)) == ["nested", "sib1", "sib2"]
    # the run's own job container, which passed its check, is all that went
    assert [s for s in steps if s[0] == "rm"] == ([] if command == "rm" else [("rm", CID)])
    assert not [s for s in steps if s[0] in ("rmtree", "callbacks")]
    assert _kept(ctl)
    if command != "rm":
        marker = ctl.registry / "runs" / RUN / "operator-termination.json"
        assert marker.is_file()


def _appeared(ctl, bind):
    nested = _job_role(ctl, bind=bind)
    ctl.fake.containers.remove(nested)
    return nested


def test_the_reap_removes_nothing_when_docker_will_not_inspect_a_job_role_container(ctl, monkeypatch):
    """The container passes `check_reap`; docker stops answering about it before the reap."""
    _seed(ctl, job=False)
    _job_role(ctl, bind=f"{ctl.registry}/runs/{RUN}")
    inspect, asked = ctl.fake._inspect, []

    def once(args):
        if args[-1] != "nested":
            return inspect(args)
        asked.append(args)
        return inspect(args) if len(asked) == 1 else ("", 1, "permission denied")

    monkeypatch.setattr(ctl.fake, "_inspect", once)

    assert "docker did not answer" in _stopped_part_way(ctl, monkeypatch, COMMANDS["rm"][0])
    assert _held(ctl) == ["sib1", "sib2", "nested"]


# ---------------------------------------------------------------- the retry after a taken port

def _take_the_port(ctl, monkeypatch, on_first) -> list[str]:
    """The first `docker run` answers that the port is taken, after `on_first(created)` had the
    container it made (None when `on_first` wants none to be made)."""
    run, made = ctl.fake._run, []

    def first_fails(args):
        if made:
            return run(args)
        created = on_first(run, args)
        made.append(created)
        return "", 125, TAKEN

    monkeypatch.setattr(ctl.fake, "_run", first_fails)
    return made


def _removals(ctl) -> list[list[str]]:
    return [a for a in ctl.recorded() if a[0] == "rm"]


def test_the_retry_removes_the_container_the_failed_attempt_created_by_its_id(ctl, monkeypatch):
    made = _take_the_port(ctl, monkeypatch, lambda run, args: run(args)[0].strip())

    res = ctl.start(RUN)

    assert res.returncode == 0, res.stderr
    assert _removals(ctl) == [["rm", "-f", made[0]]]
    cidfiles = [a[a.index("--cidfile") + 1] for a in ctl.recorded() if a[0] == "run"]
    assert len(cidfiles) == 2
    assert [c.name for c in ctl.fake.containers] == [NAME]
    assert ctl.fake.containers[0].id != made[0]


def test_the_retry_leaves_a_container_that_took_the_name_meanwhile(ctl, monkeypatch):
    others = []

    def ours_goes_another_comes(run, args):
        cid = run(args)[0].strip()
        ctl.fake.containers.remove(ctl.fake.container(cid))
        others.append(ctl.fake.add_container(NAME, cid="theirs", labels={"ralphd.run": RUN}))
        return cid

    made = _take_the_port(ctl, monkeypatch, ours_goes_another_comes)

    res = ctl.start(RUN)

    assert res.returncode == 1 and "already in use" in res.stderr, res.stderr
    assert _removals(ctl) == [["rm", "-f", made[0]]]
    assert ctl.fake.containers == others


def test_the_retry_without_an_id_removes_nothing(ctl, monkeypatch):
    others = []

    def none_created(run, args):
        others.append(ctl.fake.add_container(NAME, cid="theirs"))

    _take_the_port(ctl, monkeypatch, none_created)

    res = ctl.start(RUN)

    assert res.returncode == 1, res.stderr
    assert _removals(ctl) == []
    assert ctl.fake.containers == others


# ---------------------------------------------------------------- start over a held name

@pytest.mark.parametrize("flags", [(), ("--port", "45000")], ids=["chosen port", "explicit port"])
@pytest.mark.parametrize("state", ["running", "exited"])
def test_start_never_removes_a_container_whose_name_it_clashes_with(ctl, state, flags):
    held = ctl.fake.add_container(NAME, state=state, cid="theirs", labels={"ralphd.run": RUN})

    res = ctl.start(RUN, *flags)

    assert res.returncode == 1 and "already in use" in res.stderr, res.stderr
    assert _removals(ctl) == []
    assert ctl.fake.containers == [held]
