"""The launch record that fixtures seed for a hand-built run (`tests/launch_record_seed.py`) is one
`read_launch_record` accepts, and holds what the run's `host.json` holds."""

from __future__ import annotations

import json

import pytest

from ralphd.cli import main as cli
from ralphd.engine.state import IMAGE_RECORD_KEYS, read_launch_record
from tests.launch_record_seed import seed_launch_record

RUN = "r1"
IMAGE_ID = "sha256:" + "a" * 64


def _run(tmp_path, host: dict | None):
    """A run laid out by hand: its config dir, and its run dir with `host` as `host.json`."""
    rdir = tmp_path / "runs" / RUN
    cdir = tmp_path / "configs" / RUN
    rdir.mkdir(parents=True)
    cdir.mkdir(parents=True)
    if host is not None:
        (rdir / "host.json").write_text(json.dumps(host))
    return cdir


def _seeded(tmp_path, cdir) -> dict:
    seed_launch_record(tmp_path, RUN)
    record, why = read_launch_record(cdir, RUN)
    assert why is None
    return record


@pytest.mark.parametrize("workspaces", [
    {"workspace": "one"}, {"workspaces": {"a": "one", "b": "two"}}, {},
], ids=["workspace", "named", "none"])
def test_the_seeded_record_is_intact_and_holds_what_host_json_holds(tmp_path, workspaces):
    named = {name: str(tmp_path / path) for name, path in workspaces.get("workspaces", {}).items()}
    single = str(tmp_path / workspaces["workspace"]) if "workspace" in workspaces else None
    host = {"runId": RUN, "image": "ralphd:test", "imageId": IMAGE_ID, "network": "host"}
    if single:
        host["workspace"] = single
    if named:
        host["workspaces"] = named

    record = _seeded(tmp_path, _run(tmp_path, host))

    assert record["workspace"] == single
    assert record["workspaces"] == named
    assert record["network"] == "host"
    assert record["image"] == {**dict.fromkeys(IMAGE_RECORD_KEYS), "image": "ralphd:test", "imageId": IMAGE_ID}
    assert record["mountSources"] == {}


def test_a_run_dir_without_host_json_gets_the_default_image(tmp_path):
    record = _seeded(tmp_path, _run(tmp_path, None))

    assert record["image"]["image"] == cli.DEFAULT_IMAGE
    assert (record["workspace"], record["workspaces"], record["network"]) == (None, {}, None)


def test_the_llm_wirings_mount_sources_are_recorded(tmp_path):
    cdir = _run(tmp_path, {"runId": RUN, "image": "ralphd:test"})
    source = str(tmp_path / "keys")
    (cdir / "llm-wiring.json").write_text(json.dumps({"mounts": [f"{source}:/keys:ro", "cache:/cache"]}))

    record = _seeded(tmp_path, cdir)

    assert record["mountSources"] == {source: source, "cache": "cache"}
