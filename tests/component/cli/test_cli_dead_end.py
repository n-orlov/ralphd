"""v0.41 A: `ralphctl status` shows the dead end that a run is at. The
`dead_end` setting is gone (v0.46 R10.2): see `test_cli_ignored_settings.py`.

The same `Ctl` shape as `test_cli_prd_brief.py` (real `ralphctl`, stub
recording docker, temp registry).
"""

from __future__ import annotations

import json

from tests.component.cli.test_cli_docker import Ctl, ctl, unix_sock  # noqa: F401
from tests.covers import covers

__all__ = ["ctl", "unix_sock"]

pytestmark = covers("SPEC §10.2", "SPEC §6.2", reference=True)


def _start(c: Ctl, run_id: str, *extra: str):
    return c.run("start", "--prd", str(c.prd), "--llm", "none", "--run-id", run_id, *extra)


def test_status_shows_the_dead_end_a_run_is_at(ctl):
    assert _start(ctl, "de-status").returncode == 0
    run_dir = ctl.registry / "runs" / "de-status"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "status.json").write_text(json.dumps({
        "state": "awaiting_input",
        "deadEnd": {"kind": "unreachable", "tasks": ["001", "002"],
                    "approach": 1, "state": "escalated"}}))
    res = ctl.run("--json", "status", "de-status")
    assert res.returncode == 0, res.stderr
    shown = json.loads(res.stdout)
    assert shown["deadEnd"]["kind"] == "unreachable"
    assert "deadEndSetting" not in shown
    res = ctl.run("status", "de-status")
    assert "at a dead end: unreachable (escalated; tasks 001, 002)" in res.stdout


def test_a_run_on_the_default_prints_what_0_40_printed(ctl):
    assert _start(ctl, "de-quiet").returncode == 0
    run_dir = ctl.registry / "runs" / "de-quiet"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "status.json").write_text(json.dumps({"state": "running"}))
    shown = json.loads(ctl.run("--json", "status", "de-quiet").stdout)
    assert "deadEndSetting" not in shown and "deadEnd" not in shown
    assert "dead end" not in ctl.run("status", "de-quiet").stdout
