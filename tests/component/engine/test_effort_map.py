"""E.5: a model entry in an LLM profile (`models.<ref>.effort_map`) maps ralphd's
thinking levels (`THINKING_LEVELS`) to the strings the provider accepts. After
the hat's level and model are resolved (tier, hat, job default, a tier's own
model, `tiers.lower_bundle`) the map of the model the dispatch runs on wins over
the harness's own table for that level; an unmapped level behaves as before.

This module drives pi's real runner (a fake `pi` that dumps its argv) and reads
`--thinking`; claude-code's `effort` and codex's `model_reasoning_effort` are
read in `test_claude_code_runner.py` and `test_codex_runner.py`, which drive
those wrappers' stub CLIs. Provider and model names are invented.
"""

from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path

from ralphd.engine import config as engine_config
from ralphd.engine import tiers
from ralphd.engine.config import JobConfig
from ralphd.engine.providers import effort_map_for, read_model_settings
from ralphd.engine.runner import PiRunner

MODEL_A = "example/model-a"
MODEL_B = "example/model-b"

_ARGV_DUMPER = """\
#!/usr/bin/env python3
import json, os, sys
sys.stdin.read()
with open(os.environ["ARGV_DUMP_PATH"], "w") as f:
    json.dump(sys.argv[1:], f)
print(json.dumps({"type": "message_end",
                  "message": {"role": "assistant", "content": []},
                  "usage": {}}))
"""


def _wiring(tmp_path: Path, maps: dict | None) -> Path:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    doc: dict = {"mode": "demo", "env": {}, "mounts": []}
    if maps is not None:
        doc["models"] = {ref: {"effortMap": m} for ref, m in maps.items()}
    (cfg_dir / "llm-wiring.json").write_text(json.dumps(doc))
    return cfg_dir


def _thinking_arg(tmp_path: Path, monkeypatch, maps: dict | None, *, model: str,
                  thinking: str | None = None, effort: str | None = None):
    """The `--thinking` value pi's argv carries for `model` at the level, None
    when it carries no such flag."""
    monkeypatch.setattr(engine_config, "CONFIG_DIR", _wiring(tmp_path, maps))
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    fake = tmp_path / "fake-pi"
    fake.write_text(_ARGV_DUMPER)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    dump = tmp_path / "argv.json"
    monkeypatch.setenv("ARGV_DUMP_PATH", str(dump))
    asyncio.run(PiRunner(ws, pi_bin=str(fake)).run(
        "hi", tmp_path / "output.jsonl", model=model, thinking=thinking,
        effort=effort, timeout_s=60))
    argv = json.loads(dump.read_text())
    return argv[argv.index("--thinking") + 1] if "--thinking" in argv else None


# -- pi ----------------------------------------------------------------------------

def test_a_map_sending_max_to_high_reaches_pis_thinking_argument(tmp_path, monkeypatch):
    assert _thinking_arg(tmp_path, monkeypatch, {MODEL_A: {"max": "high"}},
                         model=MODEL_A, thinking="max") == "high"


def test_a_map_applies_to_an_effort_only_bundle(tmp_path, monkeypatch):
    assert _thinking_arg(tmp_path, monkeypatch, {MODEL_A: {"max": "high"}},
                         model=MODEL_A, effort="max") == "high"


def test_without_a_map_max_is_passed_as_before(tmp_path, monkeypatch):
    assert _thinking_arg(tmp_path, monkeypatch, None, model=MODEL_A,
                         thinking="max") == "max"


def test_an_unmapped_level_is_unchanged_beside_a_map(tmp_path, monkeypatch):
    assert _thinking_arg(tmp_path, monkeypatch, {MODEL_A: {"max": "high"}},
                         model=MODEL_A, thinking="low") == "low"


def test_another_models_map_does_not_apply(tmp_path, monkeypatch):
    assert _thinking_arg(tmp_path, monkeypatch, {MODEL_B: {"max": "high"}},
                         model=MODEL_A, thinking="max") == "max"


def test_a_map_wins_over_the_level_for_a_level_it_names(tmp_path, monkeypatch):
    assert _thinking_arg(tmp_path, monkeypatch, {MODEL_A: {"xhigh": "turbo"}},
                         model=MODEL_A, effort="xhigh") == "turbo"


def test_a_tier_override_to_another_model_uses_that_models_map(tmp_path, monkeypatch):
    maps = {MODEL_A: {"max": "low"}, MODEL_B: {"max": "high"}}
    trivial, normal = tiered_bundle("trivial"), tiered_bundle("normal")
    assert (trivial.model, normal.model) == (MODEL_B, MODEL_A)
    on_b = _thinking_arg(tmp_path / "b", monkeypatch, maps, model=trivial.model,
                         thinking=trivial.thinking, effort=trivial.effort)
    on_a = _thinking_arg(tmp_path / "a", monkeypatch, maps, model=normal.model,
                         thinking=normal.thinking, effort=normal.effort)
    assert (on_b, on_a) == ("high", "low")


def test_a_lowered_bundle_maps_the_lowered_level(tmp_path, monkeypatch):
    lowered = tiers.lower_bundle(tiered_bundle("trivial"))
    assert lowered.thinking == "xhigh"
    assert _thinking_arg(tmp_path, monkeypatch,
                         {MODEL_B: {"max": "high", "xhigh": "medium"}},
                         model=lowered.model, thinking=lowered.thinking,
                         effort=lowered.effort) == "medium"


def tiered_bundle(tier: str):
    """`worker`'s resolved bundle at `tier`: MODEL_A at `max`, with the
    `trivial` rung on its own model."""
    cfg = JobConfig(
        model=MODEL_A, thinking_overrides={"worker": "max"},
        model_tiers={"worker": {"trivial": {"model": MODEL_B, "thinking": "max"}}})
    return tiers.resolve_bundle("worker", tier, tiers.default_host_map(cfg))


# -- the persisted record ------------------------------------------------------------

def test_the_map_of_a_ref_is_read_back_from_the_wiring(tmp_path):
    cfg_dir = _wiring(tmp_path, {MODEL_A: {"max": "high"}})
    settings = read_model_settings(cfg_dir)
    assert effort_map_for(settings, MODEL_A) == {"max": "high"}
    assert effort_map_for(settings, MODEL_B) == {}
    assert effort_map_for(settings, None) == {}


def test_a_wiring_without_models_reads_as_no_maps(tmp_path):
    assert read_model_settings(_wiring(tmp_path, None)) == {}
    assert read_model_settings(tmp_path / "absent") == {}
