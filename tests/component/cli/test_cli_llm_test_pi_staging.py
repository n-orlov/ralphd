"""PRD v0.43 E.1: `ralphctl llm test` stages pi config the way a run does.

A run bind-mounts its config dir read-only at `/config`; `container/entrypoint.sh`
copies `/config/pi/*` into an agent-owned, writable `~/.pi/agent`. `llm test` used to
bind-mount each pi file read-only straight into `~/.pi/agent` and bypass the entrypoint
(`--entrypoint ralphd-engine`), so pi could not write `auth.json` beside them. These tests
compare the layout and modes the two commands stage for the same host pi directory, and run
the shipped entrypoint script to show it forwards its arguments.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from ralphd.cli import main as cli_main
from tests.component.cli.test_cli_llm_profiles import Ctl, mount_specs

REPO = Path(__file__).resolve().parent.parent.parent.parent
ENTRYPOINT = REPO / "container" / "entrypoint.sh"
PI_FILES = {
    "models.json": json.dumps({"providers": {"gw": {
        "baseUrl": "https://gw.example.invalid/v1", "apiKey": "literal-key-0123456"}}}),
    "settings.json": "{}",
    "auth.json": json.dumps({"gw": {"type": "api_key", "key": "stored-key-0123456"}}),
}


@pytest.fixture
def ctl(tmp_path, capsys):
    return Ctl(tmp_path, capsys)


def _host_home(tmp_path: Path, mode: int) -> Path:
    home = tmp_path / "home"
    pi_dir = home / ".pi" / "agent"
    pi_dir.mkdir(parents=True)
    for name, body in PI_FILES.items():
        (pi_dir / name).write_text(body)
        os.chmod(pi_dir / name, mode)
    return home


def _tree(root: Path) -> dict[str, int]:
    """Relative path -> permission bits, for every entry under `root`."""
    return {str(p.relative_to(root)): stat.S_IMODE(p.stat().st_mode)
            for p in sorted(root.rglob("*"))}


def _llm_test_stage(ctl: Ctl, monkeypatch, home: Path) -> tuple[dict[str, int], list[str]]:
    """What `llm test host` stages, read back before the CLI removes it, and the
    `docker run` argv of its one ping container."""
    seen: dict[str, dict[str, int]] = {}
    real = cli_main._llm_test_stage_pi

    def capture(resolved, headers, stage):
        mounts = real(resolved, headers, stage)
        seen["tree"] = _tree(stage)
        return mounts

    monkeypatch.setattr(cli_main, "_llm_test_stage_pi", capture)
    ctl.run("llm", "test", "host", "--image", "ralphd:pinned", env={"HOME": str(home)})
    (argv,) = [a for a in ctl.recorded() if a[:1] == ["run"] and "-d" not in a]
    return seen["tree"], argv


def test_llm_test_stages_the_pi_dir_with_the_layout_and_modes_of_a_run(
        ctl, tmp_path, monkeypatch):
    home = _host_home(tmp_path, 0o600)
    started = ctl.run("start", "--prd", str(ctl.prd), "--run-id", "tst-staging",
                      env={"HOME": str(home)})
    assert started.returncode == 0, started.stderr
    run_cfg = ctl.config_dir("tst-staging")
    run_pi = {k: v for k, v in _tree(run_cfg).items() if k == "pi" or k.startswith("pi/")}
    run_argv = next(a for a in ctl.recorded() if a[:2] == ["run", "-d"])
    assert f"{run_cfg}:/config:ro" in mount_specs(run_argv)

    stage_tree, ping_argv = _llm_test_stage(ctl, monkeypatch, home)

    assert stage_tree.keys() == run_pi.keys() == {
        "pi", "pi/models.json", "pi/settings.json", "pi/auth.json"}
    for name in PI_FILES:
        assert stage_tree[f"pi/{name}"] == run_pi[f"pi/{name}"] == 0o600
    (mount,) = mount_specs(ping_argv)
    assert mount.endswith(":/config:ro")
    assert not mount.startswith(f"{run_cfg}:")  # the CLI's own staging, not a run's dir
    # every pi file reaches `~/.pi/agent` through the entrypoint's copy, never a bind mount
    assert "/home/agent/.pi" not in " ".join(mount_specs(ping_argv))
    assert "--entrypoint" not in ping_argv


def test_llm_test_stages_group_readable_host_files_as_owner_only(ctl, tmp_path, monkeypatch):
    stage_tree, _argv = _llm_test_stage(ctl, monkeypatch, _host_home(tmp_path, 0o644))
    assert {k: v for k, v in stage_tree.items() if k != "pi"} == {
        "pi/models.json": 0o600, "pi/settings.json": 0o600, "pi/auth.json": 0o600}


def test_the_entrypoint_forwards_its_arguments_to_the_engine(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    record = tmp_path / "args.json"
    fake = bindir / "ralphd-engine"
    fake.write_text("#!/bin/sh\npython3 -c 'import json,sys; "
                    f"json.dump(sys.argv[1:], open(\"{record}\", \"w\"))' \"$@\"\n")
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "HOME": str(tmp_path)}
    res = subprocess.run(["bash", str(ENTRYPOINT), "--llm-ping", "--harness", "pi",
                          "--model", "acme/m1"], env=env, capture_output=True, text=True,
                         timeout=30)
    assert res.returncode == 0, res.stderr
    assert json.loads(record.read_text()) == [
        "--llm-ping", "--harness", "pi", "--model", "acme/m1"]
