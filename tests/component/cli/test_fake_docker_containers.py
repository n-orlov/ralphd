"""The containers of the in-process docker (`tests/docker_boundary.py`'s `FakeDocker`): what
`run` creates and `rm` forgets, what `ps` and `inspect` answer of them, and the failures a test
can set. The tests of reaping and of the ownership check stand on these answers."""

from __future__ import annotations

import json

import pytest

from ralphd.cli import main as cli_main
from tests.docker_boundary import FakeDocker, InProcessCtl, fake_docker_installed

MINE = {"ralphd.run": "r1", "ralphd.role": "sibling"}


def _run(docker: FakeDocker, name: str, *options: str, image: str = "img:1"):
    res = docker(["run", "-d", "--name", name, *options, image])
    assert res.returncode == 0, res.stderr
    return res.stdout.strip()


def _ids(docker: FakeDocker, *argv: str) -> list[str]:
    res = docker(["ps", *argv])
    assert res.returncode == 0, res.stderr
    return res.stdout.split()


@pytest.fixture
def docker():
    return FakeDocker()


@pytest.fixture
def trio(docker):
    """A running sibling, an exited job container of the same run, and a container of nobody."""
    sibling = docker.add_container("sib", labels=MINE, binds=["/host/w:/workspace"])
    job = docker.add_container("ralphd-r1", state="exited",
                               labels={"ralphd.run": "r1", "ralphd.role": "job"})
    other = docker.add_container("other", labels={"ralphd.run": ""})
    return sibling, job, other


def test_run_creates_a_container_and_writes_the_cidfile(docker, tmp_path):
    cidfile = tmp_path / "cid"
    cid = _run(docker, "one", "--cidfile", str(cidfile), "--label", "a=1", "--label=b",
               "-v", "/host/run:/run/ralphd", "--volume", "/host/c:/config:ro",
               "-e", "X=1", "--init", "--ulimit", "core=0", image="img:7")

    assert cidfile.read_text() == cid and len(cid) == 64
    [c] = docker.containers
    assert (c.id, c.name, c.state, c.image) == (cid, "one", "running", "img:7")
    assert c.labels == {"a": "1", "b": ""}
    assert c.binds == ["/host/run:/run/ralphd", "/host/c:/config:ro"]


def test_a_foreground_run_stays_exited_unless_it_asked_to_be_removed(docker, tmp_path):
    assert docker(["run", "--rm", "--cidfile", str(tmp_path / "cid"), "img"]).returncode == 0
    assert docker.containers == [] and (tmp_path / "cid").read_text()

    assert docker(["run", "--name", "kept", "img", "true"]).returncode == 0
    assert [(c.name, c.state) for c in docker.containers] == [("kept", "exited")]


def test_run_refuses_a_taken_name_and_a_cidfile_that_is_there(docker, tmp_path):
    first = _run(docker, "one")
    clash = docker(["run", "-d", "--name", "one", "img"])
    assert clash.returncode == 125 and first in clash.stderr

    (tmp_path / "cid").write_text("old")
    res = docker(["run", "-d", "--cidfile", str(tmp_path / "cid"), "img"])
    assert res.returncode == 125 and "container ID file found" in res.stderr
    assert (tmp_path / "cid").read_text() == "old" and len(docker.containers) == 1


def test_an_option_the_fake_does_not_know_fails_the_test(docker):
    with pytest.raises(AssertionError, match="--label-file"):
        docker(["run", "-d", "--label-file", "f", "img"])
    with pytest.raises(AssertionError, match="status=exited"):
        docker(["ps", "-aq", "--filter", "status=exited"])


@pytest.mark.parametrize("by", ["id", "name"])
def test_rm_force_forgets_the_container_and_no_id_is_used_again(docker, by):
    first = _run(docker, "one")
    ref = first if by == "id" else "one"

    assert docker(["rm", "-f", ref]).returncode == 0
    assert docker.containers == []
    assert docker(["inspect", ref]).returncode == 1
    assert docker(["rm", "-f", ref]).returncode == 0, "`rm -f` of no container succeeds"
    assert _run(docker, "one") != first


def test_rm_without_force_leaves_a_running_and_names_a_missing_container(docker, trio):
    sibling, job, _ = trio
    res = docker(["rm", sibling.name, job.name, "gone"])
    assert res.returncode == 1
    assert "container is running" in res.stderr and "No such container: gone" in res.stderr
    assert docker.named("sib") is sibling and docker.named("ralphd-r1") is None


def test_ps_filters_by_label_and_lists_the_stopped_only_under_a(docker, trio):
    sibling, job, other = (c.id[:12] for c in trio)
    run = "label=ralphd.run=r1"

    assert _ids(docker, "-q") == [other, sibling]
    assert _ids(docker, "-aq") == [other, job, sibling]
    assert _ids(docker, "-a", "-q", "--filter", "label=ralphd.run") == [other, job, sibling]
    assert _ids(docker, "-aq", "--filter", run) == [job, sibling]
    assert _ids(docker, "-q", "--filter", run) == [sibling]
    assert _ids(docker, "-aq", "--filter", run, "--filter", "label=ralphd.role=job") == [job]
    assert _ids(docker, "-aq", "--filter", "label=ralphd.run=") == [other]
    assert _ids(docker, "-aq", "--filter", "label=ralphd.run=r2") == []


def test_ps_format_prints_fields_and_labels(docker, trio):
    sibling, job, _ = trio
    res = docker(["ps", "-a", "--no-trunc", "--filter", "label=ralphd.role", "--format",
                  '{{.ID}}\\t{{.Names}} {{.State}} [{{.Label "ralphd.role"}}] '
                  '[{{.Label "ralphd.reap"}}]'])
    assert res.stdout.splitlines() == [f"{job.id}\tralphd-r1 exited [job] []",
                                       f"{sibling.id}\tsib running [sibling] []"]


@pytest.mark.parametrize("by", ["id", "short id", "name"])
def test_inspect_answers_with_labels_binds_and_state(docker, trio, by):
    sibling = trio[0]
    ref = {"id": sibling.id, "short id": sibling.id[:12], "name": "sib"}[by]

    res = docker(["inspect", ref])
    assert res.returncode == 0, res.stderr
    [got] = json.loads(res.stdout)
    assert (got["Id"], got["Name"]) == (sibling.id, "/sib")
    assert got["Config"]["Labels"] == MINE
    assert got["HostConfig"]["Binds"] == ["/host/w:/workspace"]
    assert got["State"] == {"Status": "running", "Running": True, "ExitCode": 0}

    def formatted(fmt):
        return docker(["inspect", "--format", fmt, ref]).stdout.strip()

    assert formatted("{{.Id}}") == sibling.id
    assert json.loads(formatted("{{json .Config.Labels}}")) == MINE
    assert json.loads(formatted("{{json .HostConfig.Binds}}")) == ["/host/w:/workspace"]
    assert formatted('{{index .Config.Labels "ralphd.run"}}') == "r1"
    assert formatted("{{.State.Status}} {{.State.Running}}") == "running true"


def test_inspect_of_a_missing_container_gives_docker_s_own_message(docker, trio):
    res = docker(["inspect", "nothing"])
    assert res.returncode == 1 and json.loads(res.stdout) == []
    assert cli_main._is_missing_container_answer(res.stderr, "nothing")

    formatted = docker(["inspect", "--format", "{{.State.Running}}", "nothing"])
    assert formatted.returncode == 1 and formatted.stdout == ""


def test_a_test_can_make_a_listing_an_inspection_or_a_removal_fail(docker, trio):
    docker.ps_error = "listing refused"
    docker.inspect_error = "inspection refused"
    docker.rm_error = "removal refused"

    for argv, message in ((["ps", "-aq"], "listing refused"),
                          (["inspect", "sib"], "inspection refused"),
                          (["rm", "-f", "sib"], "removal refused")):
        res = docker(argv)
        assert (res.returncode, res.stdout, res.stderr) == (1, "", message), argv
    assert docker.named("sib") is trio[0], "a removal that failed removes nothing"


def test_the_name_sets_read_and_state_the_containers(docker, trio):
    assert set(docker.live) == {"sib", "other"} and set(docker.exited) == {"ralphd-r1"}
    assert set(docker.records) == {"sib", "other", "ralphd-r1"}

    docker.exited.add("sib")
    docker.live.add("new")
    assert docker.named("sib") is trio[0] and trio[0].state == "exited"
    assert docker.named("new").state == "running"

    docker.exited.clear()
    assert [c.name for c in docker.containers] == ["other", "new"]


@pytest.mark.parametrize("keep", [False, True])
def test_the_job_container_of_start_is_held_with_its_labels_and_binds(
        tmp_path, monkeypatch, capsys, keep):
    with fake_docker_installed(monkeypatch, tmp_path) as fake:
        ctl = InProcessCtl(tmp_path, capsys, fake)
        ctl.keep_containers = keep
        res = ctl.start("held")
        assert res.returncode == 0, res.stderr

        if not keep:
            assert fake.containers == []
            return
        job = fake.container(ctl.host_json("held")["container"])
        assert (job.name, job.state) == ("ralphd-held", "running")
        assert job.labels == {"ralphd.run": "held", "ralphd.role": "job"}
        assert f"{ctl.registry / 'runs' / 'held'}:/run/ralphd" in job.binds
