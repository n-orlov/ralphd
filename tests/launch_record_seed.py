"""An intact launch record (PRD H.2) for a hand-built run that a test resumes.

`ralphctl start` writes `launch.json` itself. A fixture that lays out a run by hand calls
`seed_launch_record` after it wrote `host.json` (and `llm-wiring.json`, if the run has one).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from ralphd.cli import main as cli
from ralphd.engine.state import image_record_from, write_launch_record


def seed_launch_record(registry: Path, run_id: str) -> None:
    """Write run `run_id`'s launch record from the workspace, image and network its `host.json`
    holds. A run dir without a `host.json`, or one that names no image, gets the default image,
    which is what a resume of it runs."""
    host_json = Path(registry) / "runs" / run_id / "host.json"
    host = json.loads(host_json.read_text()) if host_json.exists() else {}
    cdir = Path(registry) / "configs" / run_id
    image = image_record_from(host)
    image["image"] = image["image"] or cli.DEFAULT_IMAGE
    workspace = host.get("workspace")
    write_launch_record(cdir, run_id, cli._launch_record(
        run_id,
        workspace=os.path.realpath(workspace) if workspace else None,
        workspaces={name: os.path.realpath(path) for name, path in (host.get("workspaces") or {}).items()},
        image=image, network=host.get("network"),
        mount_sources=cli._resolved_mount_sources(cli._read_llm_wiring(cdir)["mounts"])))
