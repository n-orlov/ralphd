"""A user who sets nothing gets today's `start`, `resume`, `stop`, `rm` and `doctor`: the container
name, job labels, mounts, variables, ports and results (F). The differences F.3 states are pinned
as differences. With `RALPHD_REGISTRY` set, none of the five touches the default state directory."""

from __future__ import annotations

import json
import types

import pytest

from ralphd.cli import main as cli
from tests.docker_boundary import InProcessCtl, fake_docker_installed, reap_listing

RUN = "r1"
NAME = f"ralphd-{RUN}"
IMAGE = "ralphd:test"
PORT = "45000"
INSPECT = ["inspect", "--type", "container", NAME]


def _files(root) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.fixture
def ctl(tmp_path, monkeypatch, capsys):
    """A `ralphctl` with nothing set but `RALPHD_REGISTRY`, beside a default state directory
    that every command would fail on if it read it, and must leave as it is."""
    home = tmp_path / "home"
    default = home / ".ralphd"
    (default / "runs" / RUN).mkdir(parents=True)
    (default / "runs" / RUN / "status.json").write_text("not json")
    (default / "config.yaml").write_text("label_prefix: Not-Valid\ndocker_reap: bogus\n")
    before = _files(default)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("RALPHD_LABEL_PREFIX", raising=False)
    # the teardown waits for the engine to shut down: no real wait in a test
    monkeypatch.setattr(cli, "time", types.SimpleNamespace(**{**vars(cli.time), "sleep": lambda seconds: None}))
    monkeypatch.setattr(cli, "api", lambda *a, **kw: cli.die(4, "API unreachable"))
    with fake_docker_installed(monkeypatch, tmp_path) as fake:
        runner = InProcessCtl(tmp_path, capsys, fake)
        runner.keep_containers = True
        yield runner
    assert _files(default) == before
    assert sorted(p.name for p in default.iterdir()) == ["config.yaml", "runs"]
    assert [p.name for p in (default / "runs").iterdir()] == [RUN]


def _start(ctl):
    workspace = ctl.tmp / "ws"
    workspace.mkdir()
    res = ctl.start(RUN, "--port", PORT, "--image", IMAGE, "--workspace", str(workspace), "--env", "A=b")
    assert res.returncode == 0, res.stderr
    return res


def _finish(ctl, state: str = "succeeded") -> None:
    (ctl.registry / "runs" / RUN / "status.json").write_text(
        json.dumps({"runId": RUN, "state": state, "schemaVersion": 1}))
    ctl.fake.named(NAME).state = "exited"


def _launched(ctl) -> list[str]:
    """The one `docker run`, its random token masked and the fresh `--cidfile` path taken out."""
    [argv] = ctl.of("run")
    at = argv.index("--cidfile")
    argv = argv[:at] + argv[at + 2:]
    return ["RALPHD_CONTROL_TOKEN=*" if a.startswith("RALPHD_CONTROL_TOKEN=") else a for a in argv]


def _argv(ctl, variables: list[str]) -> list[str]:
    run, cfg = ctl.registry / "runs" / RUN, ctl.config_dir(RUN)
    return [
        "run", "-d", "--name", NAME, "--init", "--ulimit", "core=0",
        "-p", f"127.0.0.1:{PORT}:7777",
        "--label", f"ralphd.run={RUN}", "--label", "ralphd.role=job",
        "-v", f"{run}:/run/ralphd",
        "-v", f"{cfg}:/config:ro",
        "-v", f"{cfg}/run-secrets:/var/lib/ralphd/run-secrets",
        "-v", f"{cfg}/record:/var/lib/ralphd/record",
        "-v", f"{ctl.tmp}/ws:/workspace",
        *[word for value in variables for word in ("-e", value)],
        IMAGE,
    ]


def _host(ctl) -> dict:
    meta = ctl.host_json(RUN)
    return {key: meta[key] for key in ("runId", "port", "apiUrl", "image", "workspace")}


def _todays_host(ctl) -> dict:
    return {"runId": RUN, "port": int(PORT), "apiUrl": f"http://127.0.0.1:{PORT}", "image": IMAGE,
            "workspace": str(ctl.tmp / "ws")}


def test_start(ctl):
    res = _start(ctl)

    assert _launched(ctl) == _argv(ctl, [f"RALPHD_SELF_CONTAINER_ID={NAME}", "A=b", "RALPHD_CONTROL_TOKEN=*"])
    cid = ctl.fake.named(NAME).id
    assert res.stdout == f"{RUN}\n  container: {cid[:12]}\n  api: http://127.0.0.1:{PORT}\n"
    assert _host(ctl) == _todays_host(ctl)


def test_resume(ctl):
    _start(ctl)
    _finish(ctl)
    old = ctl.fake.named(NAME).id
    ctl.forget()

    res = ctl.run("resume", RUN, "--port", PORT, "--image", IMAGE, "--iterations", "+5")

    assert res.returncode == 0, res.stderr
    assert _launched(ctl) == _argv(ctl, ["RALPHD_CONTROL_TOKEN=*", "A=b", f"RALPHD_SELF_CONTAINER_ID={NAME}"])
    assert ["rm", "-f", old] in ctl.recorded()
    cid = ctl.fake.named(NAME).id
    assert cid != old
    assert res.stdout == f"{RUN} resumed\n  container: {cid[:12]}\n  api: http://127.0.0.1:{PORT}\n"
    assert _host(ctl) == _todays_host(ctl)


def _with_a_sibling(ctl) -> str:
    _start(ctl)
    _finish(ctl)
    ctl.fake.add_container("sib", labels={"ralphd.run": RUN, "ralphd.role": "sibling"})
    ctl.forget()
    return ctl.fake.named(NAME).id


def test_stop(ctl):
    cid = _with_a_sibling(ctl)

    res = ctl.run("stop", RUN)

    assert res.returncode == 0, res.stderr
    assert res.stdout == f"stopped {RUN} (run dir kept)\n"
    assert ctl.recorded()[0] == INSPECT
    assert reap_listing(RUN) in ctl.recorded()
    assert ["rm", "-f", cid] in ctl.of("rm")
    assert ctl.fake.containers == []
    assert (ctl.registry / "runs" / RUN).is_dir() and ctl.config_dir(RUN).is_dir()


@pytest.mark.parametrize("force", [(), ("--force",)], ids=["rm", "rm-force"])
def test_rm(ctl, force):
    cid = _with_a_sibling(ctl)
    if not force:
        ctl.fake.containers.remove(ctl.fake.named(NAME))     # plain `rm` asks for `stop` first

    res = ctl.run("rm", RUN, "--yes", *force)

    assert res.returncode == 0, res.stderr
    assert res.stdout == (f"stopped and removed {RUN}\n" if force else f"removed {RUN}\n")
    assert ctl.recorded()[0] == INSPECT
    assert reap_listing(RUN) in ctl.recorded()
    assert (["rm", "-f", cid] in ctl.of("rm")) == bool(force)
    assert ctl.fake.containers == []
    assert not (ctl.registry / "runs" / RUN).exists() and not ctl.config_dir(RUN).exists()


def test_rm_of_a_run_with_its_container_says_to_stop_it_first(ctl):
    _with_a_sibling(ctl)

    res = ctl.run("rm", RUN, "--yes")

    assert res.returncode == 5 and "`stop` first" in res.stderr, res.stderr
    assert len(ctl.fake.containers) == 2


def test_doctor(ctl):
    _with_a_sibling(ctl)
    _finish(ctl, "running")
    stray = ctl.fake.add_container("stray", labels={"ralphd.run": "gone-run", "ralphd.role": "sibling"})
    ctl.forget()

    res = ctl.run("doctor")

    assert res.returncode in (0, 1), res.stderr        # by what this host has installed
    assert "✓ docker" in res.stdout and "✓ registry\n" in res.stdout
    assert ("! stray ralphd.run containers (no matching run dir):\n"
            f"    {stray.id[:12]}  ralphd.run=gone-run\n"
            "  clean up with: docker rm -f <id>") in res.stdout
    assert f"{RUN}  container={NAME} (exited)" in res.stdout
    assert ctl.of("ps") == [["ps", "-aq", "--filter", "label=ralphd.run"]]
    assert ["inspect", "--format", "{{.State.Running}}", NAME] in ctl.recorded()
    assert ctl.of("rm") == [] and ctl.fake.run_argvs() == []


# --------------------------------------------------------------------------
# what F.3 changes for a user who sets nothing
# --------------------------------------------------------------------------
def test_stop_of_an_unknown_id_with_no_container_no_longer_reaps_by_label(ctl):
    ctl.fake.add_container("sib", labels={"ralphd.run": "unknown", "ralphd.role": "sibling"})

    res = ctl.run("stop", "unknown")

    assert res.returncode == 3 and "run unknown not found" in res.stderr, res.stderr
    assert len(ctl.fake.containers) == 1


def test_stop_no_longer_goes_on_when_docker_cannot_answer_the_inspection(ctl):
    _with_a_sibling(ctl)
    ctl.fake.inspect_error = "permission denied"

    res = ctl.run("stop", RUN)

    assert res.returncode == 5, res.stderr
    assert ctl.of("rm") == [] and len(ctl.fake.containers) == 2
