"""Black-box tests for the enriched `ralphctl doctor` checks (PRD req 20):
default LLM profile resolution, registry schema, and dangling-container
checks in both directions. Each test drives `ralphctl` in-process through
`cli.main.main()` + `capsys` (task 036, requirement F.1) with RALPHD_DOCKER
pointing at the recording stub (tests/stub-docker/docker) and RALPHD_REGISTRY
at a tmp dir.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.conftest import call_ralphctl_in_process

REPO = Path(__file__).parent.parent.parent.parent
# v0.43 E.2: the pinned stub behind a wrapper that answers a missing container as a daemon does.
STUB_DOCKER = REPO / "tests" / "stub-docker-daemon" / "docker"


class Ctl:
    def __init__(self, tmp: Path, capsys):
        self.tmp = tmp
        self.capsys = capsys
        self.registry = tmp / "registry"
        self.registry.mkdir()
        self.log = tmp / "docker-argv.jsonl"

    def run(self, *argv: str, env: dict | None = None) -> subprocess.CompletedProcess:
        full_env = {
            **os.environ,
            "RALPHD_DOCKER": str(STUB_DOCKER),
            "RALPHD_REGISTRY": str(self.registry),
            "STUB_DOCKER_LOG": str(self.log),
            **(env or {}),
        }
        return call_ralphctl_in_process(list(argv), env=full_env, capsys=self.capsys)

    def doctor(self, env: dict | None = None) -> dict:
        res = self.run("--json", "doctor", env=env)
        return json.loads(res.stdout)


@pytest.fixture
def ctl(tmp_path, capsys):
    return Ctl(tmp_path, capsys)


def _base_env() -> dict:
    """Makes the docker/image/registry/pi_host_config checks pass so a test
    can isolate the new checks without noise (image inspect always exits 0
    for the stub; pi_host_config only depends on $HOME which pytest's tmp
    HOME already lacks -- fine, we don't assert on it)."""
    return {"STUB_DOCKER_INSPECT_OK": "1"}


def test_doctor_default_profile_host_resolves_trivially(ctl):
    """No config.yaml at all -> default profile is the builtin 'host',
    which always 'resolves' (nothing to look up)."""
    doc = ctl.doctor(env=_base_env())
    assert doc["checks"]["default_llm_profile"] is True
    assert doc["defaultLlmProfile"] == "host"
    assert doc["defaultLlmProfileError"] is None


def test_doctor_unresolvable_default_profile_fails_check(ctl):
    (ctl.registry / "config.yaml").write_text(
        yaml.safe_dump({"default_llm_profile": "broken"}))
    pdir = ctl.registry / "llm-profiles"
    pdir.mkdir()
    (pdir / "broken.yaml").write_text(yaml.safe_dump(
        {"env": {"SECRET": "${env:TOTALLY_UNSET_VAR_XYZ}"}}))
    doc = ctl.doctor(env=_base_env())
    assert doc["checks"]["default_llm_profile"] is False
    assert doc["defaultLlmProfile"] == "broken"
    assert "TOTALLY_UNSET_VAR_XYZ" in doc["defaultLlmProfileError"]
    assert doc["ok"] is False


def test_doctor_resolvable_named_default_profile_passes(ctl):
    (ctl.registry / "config.yaml").write_text(
        yaml.safe_dump({"default_llm_profile": "fine"}))
    pdir = ctl.registry / "llm-profiles"
    pdir.mkdir()
    (pdir / "fine.yaml").write_text(yaml.safe_dump(
        {"model": "some-model", "env": {"LITERAL": "value"}}))
    doc = ctl.doctor(env=_base_env())
    assert doc["checks"]["default_llm_profile"] is True
    assert doc["defaultLlmProfileError"] is None


def test_doctor_malformed_llm_profile_fails_registry_schema(ctl):
    pdir = ctl.registry / "llm-profiles"
    pdir.mkdir()
    (pdir / "corrupt.yaml").write_text("not: valid: yaml: [[[")
    doc = ctl.doctor(env=_base_env())
    assert doc["checks"]["registry_schema"] is False
    assert any("corrupt.yaml" in issue for issue in doc["registryIssues"])
    assert doc["ok"] is False


def test_doctor_schema_version_too_new_fails_registry_schema(ctl):
    rdir = ctl.registry / "runs" / "future-run"
    rdir.mkdir(parents=True)
    (rdir / "status.json").write_text(json.dumps({"schemaVersion": 999}))
    doc = ctl.doctor(env=_base_env())
    assert doc["checks"]["registry_schema"] is False
    assert any("future-run" in issue and "999" in issue
               for issue in doc["registryIssues"])


def test_doctor_clean_registry_passes_schema_check(ctl):
    rdir = ctl.registry / "runs" / "ok-run"
    rdir.mkdir(parents=True)
    (rdir / "status.json").write_text(json.dumps({"schemaVersion": 1, "state": "succeeded"}))
    doc = ctl.doctor(env=_base_env())
    assert doc["checks"]["registry_schema"] is True
    assert doc["registryIssues"] == []


def test_doctor_stray_container_reported_non_fatal(ctl):
    """Direction 1 (pre-existing): a labeled container with no run dir at
    all. Kept here to prove it still coexists with the new checks and stays
    report-only."""
    (ctl.registry / "runs" / "live-run").mkdir(parents=True)
    labels = {"c-live": "live-run", "c-stray": "gone-run"}
    env = {**_base_env(), "STUB_DOCKER_PS_IDS": "c-live,c-stray",
           "STUB_DOCKER_INSPECT_LABELS": json.dumps(labels)}
    doc = ctl.doctor(env=env)
    assert doc["strayContainers"] == [{"id": "c-stray", "runId": "gone-run"}]
    assert doc["ok"] == all(doc["checks"].values())


def test_doctor_dangling_registry_entry_reported_non_fatal(ctl):
    """Direction 2 (new): a run dir recorded as `state: running` whose
    container no longer exists at all -- the reverse of a stray container.
    Never affects `ok`."""
    rdir = ctl.registry / "runs" / "orphaned-run"
    rdir.mkdir(parents=True)
    (rdir / "status.json").write_text(json.dumps({"state": "running", "schemaVersion": 1}))
    # STUB_DOCKER_CONTAINERS deliberately omits ralphd-orphaned-run, so
    # `docker inspect --format {{.State.Running}}` on it exits nonzero.
    env = {**_base_env(), "STUB_DOCKER_CONTAINERS": "some-other-container"}
    doc = ctl.doctor(env=env)
    assert doc["danglingRegistryEntries"] == [
        {"runId": "orphaned-run", "container": "ralphd-orphaned-run",
         # task 021 (#31): each entry names which dangling shape it is
         "liveness": "absent"}]
    assert doc["ok"] == all(doc["checks"].values())


def test_doctor_running_registry_entry_with_live_container_not_dangling(ctl):
    rdir = ctl.registry / "runs" / "alive-run"
    rdir.mkdir(parents=True)
    (rdir / "status.json").write_text(json.dumps({"state": "running", "schemaVersion": 1}))
    env = {**_base_env(), "STUB_DOCKER_CONTAINERS": "ralphd-alive-run",
           "STUB_DOCKER_RUNNING": "ralphd-alive-run"}
    doc = ctl.doctor(env=env)
    assert doc["danglingRegistryEntries"] == []


def test_doctor_json_shape_stable(ctl):
    doc = ctl.doctor(env=_base_env())
    for key in ("ok", "checks", "strayContainers", "danglingRegistryEntries",
                "registryIssues", "defaultLlmProfile", "defaultLlmProfileError",
                "hostNetworkApiBindNote"):
        assert key in doc
    for key in ("docker", "image", "registry", "pi_host_config",
                "default_llm_profile", "registry_schema"):
        assert key in doc["checks"]


def test_doctor_notes_host_network_api_bind_exposure_when_configured(ctl):
    """task 006: registry config `network: host` -> doctor's report notes
    the API binds --api-bind directly with no docker port-publish
    isolation. Report-only, never affects `ok`."""
    (ctl.registry / "config.yaml").write_text(yaml.safe_dump({"network": "host"}))
    doc = ctl.doctor(env=_base_env())
    assert doc["hostNetworkApiBindNote"] is not None
    assert "host" in doc["hostNetworkApiBindNote"]
    assert "--api-bind" in doc["hostNetworkApiBindNote"]
    assert doc["ok"] == all(doc["checks"].values())

    res = ctl.run("doctor", env=_base_env())
    assert "--api-bind" in res.stdout


def test_doctor_no_host_network_note_when_not_configured(ctl):
    doc = ctl.doctor(env=_base_env())
    assert doc["hostNetworkApiBindNote"] is None

    (ctl.registry / "config.yaml").write_text(yaml.safe_dump({"network": "my-tailnet"}))
    doc = ctl.doctor(env=_base_env())
    assert doc["hostNetworkApiBindNote"] is None
