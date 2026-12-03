"""The scenario DSL: YAML in, ``Scenario`` out. ``parse`` is the reference for docs/testing.md
(a component test fails when the doc and the parser disagree)."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

# The one directory every layer reads scenarios from (L1 component tests, L2 workers).
SCENARIO_DIR = Path(__file__).resolve().parent.parent / "scenarios"

# The ten hats (`ralphd.engine.config.MODEL_HATS`).
HATS = ("planning", "worker", "verify", "review", "plan_review", "verdict_gate", "steer",
        "reflect", "router", "brief")
STEP_KINDS = ("think", "tool_call", "file_edit", "claim", "fail", "hang", "ignore_signal",
              "emit_usage")
TOP_KEYS = ("name", "description", "expect", "model", "phases", "legacy")
LEGACY_FRONTENDS = ("pi", "claude", "codex")
SCENARIO_ENV = "MOCKAGENT_SCENARIO"


class ScenarioError(ValueError):
    pass


@dataclass
class Step:
    kind: str
    arg: object


@dataclass
class Scenario:
    name: str
    phases: dict = field(default_factory=dict)   # hat -> list[list[Step]] (one per visit)
    expect: dict = field(default_factory=dict)
    model: str | None = None
    description: str = ""
    legacy: dict | None = None    # {frontend, env}: a shim's STUB_* environment, see parse

    def steps_for(self, hat: str | None, visit: int) -> list[Step] | None:
        visits = self.phases.get(hat) if hat else None
        if not visits:
            return None
        return visits[min(max(visit, 1), len(visits)) - 1]


def _parse_steps(raw, where: str) -> list[Step]:
    if not isinstance(raw, list):
        raise ScenarioError(f"{where}: steps must be a list")
    out = []
    for i, item in enumerate(raw):
        if isinstance(item, str):          # a bare kind with no argument: "- hang"
            item = {item: None}
        if not isinstance(item, dict) or len(item) != 1:
            raise ScenarioError(f"{where}[{i}]: a step is a one-key mapping")
        ((kind, arg),) = item.items()
        if kind not in STEP_KINDS:
            raise ScenarioError(f"{where}[{i}]: unknown step kind {kind!r}")
        out.append(Step(kind, arg))
    return out


def _parse_legacy(raw) -> dict | None:
    """``legacy: {frontend: pi|claude|codex, env: {STUB_X: "value"}}``: the scripted behaviour
    of a former stub program, selected and tuned by the ``STUB_*`` environment a shim
    translated into this scenario. ``phases`` does not apply to it."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) - {"frontend", "env"}:
        raise ScenarioError("legacy: a mapping of exactly {frontend, env}")
    if raw.get("frontend") not in LEGACY_FRONTENDS:
        raise ScenarioError(f"legacy.frontend: one of {', '.join(LEGACY_FRONTENDS)}")
    env = raw.get("env") or {}
    if not isinstance(env, dict) or not all(
            isinstance(k, str) and k.startswith("STUB_") and isinstance(v, str)
            for k, v in env.items()):
        raise ScenarioError("legacy.env: a mapping of STUB_* names to string values")
    return {"frontend": raw["frontend"], "env": dict(env)}


def parse(doc) -> Scenario:
    if not isinstance(doc, dict):
        raise ScenarioError("scenario must be a mapping")
    extra = set(doc) - set(TOP_KEYS)
    if extra:
        raise ScenarioError(f"unknown top-level keys: {sorted(extra)}")
    phases: dict = {}
    for hat, body in (doc.get("phases") or {}).items():
        if hat not in HATS:
            raise ScenarioError(f"unknown phase {hat!r}")
        if isinstance(body, dict):
            if set(body) != {"visits"} or not isinstance(body["visits"], list):
                raise ScenarioError(f"phases.{hat}: a mapping must be exactly {{visits: [...]}}")
            phases[hat] = [_parse_steps(v, f"phases.{hat}.visits[{i}]")
                           for i, v in enumerate(body["visits"])]
        else:
            phases[hat] = [_parse_steps(body, f"phases.{hat}")]
    return Scenario(name=str(doc.get("name", "unnamed")), phases=phases,
                    expect=doc.get("expect") or {}, model=doc.get("model"),
                    description=str(doc.get("description", "")),
                    legacy=_parse_legacy(doc.get("legacy")))


def resolve(ref: str) -> Path:
    """A scenario reference is a path, or a bare name looked up in SCENARIO_DIR."""
    p = Path(ref)
    if p.is_file():
        return p
    for cand in (SCENARIO_DIR / ref, SCENARIO_DIR / f"{ref}.yaml"):
        if cand.is_file():
            return cand
    raise ScenarioError(f"no scenario {ref!r} (not a file, not in {SCENARIO_DIR})")


def load(ref: str) -> Scenario:
    path = resolve(ref)
    with open(path) as fh:
        if path.suffix == ".json":     # a shim's translation: stdlib only, no YAML reader needed
            return parse(json.load(fh))
        import yaml
        return parse(yaml.safe_load(fh))


def load_from_env() -> tuple[Scenario, str | None]:
    ref = os.environ.get(SCENARIO_ENV)
    if not ref:
        return Scenario(name="default"), None
    return load(ref), str(resolve(ref))


def list_scenarios() -> list[str]:
    return sorted(p.stem for p in SCENARIO_DIR.glob("*.yaml"))
