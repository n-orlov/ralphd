#!/usr/bin/env python3
"""The whole-module shard plan of the gate (PRD E.3): read per-test durations from a
Jenkins build's archived junit XML, cut the `unit`, `component` and `e2e and gate`
selections into balanced whole-module shards, and write ci/shard-plan.json.

    ci/shard_plan.py --build-url <a ralphd/ci build's URL>   # durations from its archived junit
    ci/shard_plan.py --junit junit-dir-or-file ...           # durations from local junit XML
    ci/shard_plan.py --check                                 # the shard guard, against collection
    ci/shard_plan.py --emit                                  # the gate's stages, one line per shard
    ci/shard_plan.py --shard <id>                            # what one shard runs

How many shards: the count is DERIVED from a target duration of recorded test time per
shard, never fixed. The target is `--target-seconds`, else $SHARD_TARGET_SECONDS, else
DEFAULT_TARGET_SECONDS. An explicit count, `--shards` or $SHARD_COUNT, overrides the target
(for each selection, clipped to its number of modules). A Jenkins parameter of either name
reaches this script as an environment variable.

`--emit` and `--shard` are what the Jenkinsfile and ci/jenkins-tier.sh read: they take the plan
as checked in, or re-cut it from the recorded seconds it holds per module when
$SHARD_TARGET_SECONDS or $SHARD_COUNT asks for a different cut than the plan was written with
(`resolve_plan`). Neither one collects tests.

Every shard and lane has a `class` (`light`, `docker` or `heavy`): the selection's base class, or
`heavy` when a recorded peak (`--peaks`, kept in the plan's `module_peaks`) is above LIGHT_BUDGET.
`--check` fails on a shard whose class is missing or not what its peaks give.

A module is cut whole, except in target mode: a module whose recorded time is above the target is
packed by test node, from the per-test times the junit records (`cut_split`), so its nodes spread
over several shards of the module's resource class and no shard's recorded time is above the
target unless the shard is one node. An explicit count keeps whole modules (`cut`). Items are
placed longest first, then rebalanced over the same number of shards when that stays inside the
same bound. `--check` names a single node recorded above the target, which nothing can split.
A target or count the environment sets is held to the same checks: `--check` guards the plan the
environment resolves to, and `--emit` and `--shard` refuse (exit 1) a resolved plan that fails the
checks that need no collection (`resolved_problems`).

Stdlib only. The shard guard (`plan_problems`) compares a plan with the node set of
`pytest --collect-only`; tests/component/docs/test_shard_plan.py runs it on the real tree.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PLAN_FILE = REPO_ROOT / "ci" / "shard-plan.json"
SCHEMA = 1

DEFAULT_TARGET_SECONDS = 240.0
# A collected node the durations never recorded (new since the build) counts this much.
DEFAULT_NODE_SECONDS = 0.1

TARGET_ENV = "SHARD_TARGET_SECONDS"
COUNT_ENV = "SHARD_COUNT"

# name -> (marker expression of pytest -m, label parameter the shards' node() takes,
#          whether the shards need a docker host, the selection's base class)
SELECTIONS: dict[str, dict] = {
    "unit": {"marker": "unit", "label_parameter": "AGENT_LABEL", "needs_docker_label": False,
             "class": "light"},
    "component": {"marker": "component", "label_parameter": "AGENT_LABEL",
                  "needs_docker_label": False, "class": "light"},
    "e2e-gate": {"marker": "e2e and gate", "label_parameter": "DOCKER_AGENT_LABEL",
                 "needs_docker_label": True, "class": "docker"},
}

# The class of a shard or lane (PRD C.1): the kind of worker it asks for. A selection has a base
# class (`light` for unit and component, `docker` for the e2e-gate shards, which drive a docker
# host); a shard is `heavy` instead when its RECORDED peak memory or CPU is above the light budget.
# `mutation` is the class of the shards of ci/mutation.Jenkinsfile and never appears in a plan file
# of the gate or the extended matrix.
CLASSES = ("light", "docker", "heavy")
MUTATION_CLASS = "mutation"
HEAVY = "heavy"

# The most a `light` shard may peak at, in megabytes of memory and in CPUs busy at once.
LIGHT_BUDGET: dict[str, float] = {"memory_mb": 4096.0, "cpus": 4.0}

# The gate's fixed lanes beside the shards (the Jenkinsfile's GATE_LANES) and their class.
LANES: dict[str, str] = {"lint": "light", "browser-gate": "light"}

# Modules that must share one shard, per selection: module -> group. A group is
# {"modules": [...], "reason": "..."}. Empty for every selection: the L2 harness runs each
# e2e-gate module in its own pytest session. The session fixture builds nothing another
# module's session needs, the images are content-hashed (the same tag on any host), every stack
# object carries its own attempt label, and the session-start reap spares a live creator and
# anything created on another host. Two gate modules therefore run apart, on one docker host
# or two.
INSEPARABLE: dict[str, list[dict]] = {name: [] for name in SELECTIONS}
INSEPARABLE_NOTE = (
    "no e2e-gate module needs another: each runs in its own pytest session on its own stack "
    "(content-hashed images, per-attempt labels, a session-start reap that spares live "
    "creators and other hosts' objects)")

# What the plan's markers collection needs: one `--collect-only` session, node id -> markers.
MARKERS_PLUGIN_DIR = REPO_ROOT / "tests"


class PlanError(Exception):
    """A usage or input problem, reported as exit 2."""


# --- durations -------------------------------------------------------------------------------

def module_of(node_id: str) -> str:
    return node_id.split("::", 1)[0]


def read_junit(paths: Iterable[Path], modules: set[str]) -> tuple[dict[str, float], int]:
    """Node id -> recorded seconds from junit XML files (a directory contributes its
    `*.xml`), and the number of testcase records no collected module explained. A node
    recorded twice adds up."""
    files: list[Path] = []
    for path in paths:
        files.extend(sorted(path.glob("*.xml")) if path.is_dir() else [path])
    durations: dict[str, float] = {}
    unmatched = 0
    for file in files:
        for case in ET.parse(file).iter("testcase"):
            classname = case.get("classname", "")
            name = case.get("name", "")
            parts = classname.split(".")
            node = None
            for i in range(len(parts), 0, -1):
                module = "/".join(parts[:i]) + ".py"
                if module in modules:
                    node = "::".join([module, *parts[i:], name])
                    break
            if node is None:
                unmatched += 1
                continue
            durations[node] = durations.get(node, 0.0) + float(case.get("time", "0") or 0)
    return durations, unmatched


Fetch = Callable[[str], bytes]


def _http_fetch(url: str) -> bytes:
    request = urllib.request.Request(url)
    user, token = os.environ.get("JENKINS_USER"), os.environ.get("JENKINS_TOKEN")
    if user and token:
        import base64
        request.add_header("Authorization", "Basic "
                           + base64.b64encode(f"{user}:{token}".encode()).decode())
    with urllib.request.urlopen(request, timeout=120) as response:  # noqa: S310
        return response.read()


def fetch_build_junit(build_url: str, into: Path, fetch: Fetch = _http_fetch) -> list[Path]:
    """Download the `*.xml` artifacts of a Jenkins build whose relative path names a junit
    file, into `into`. The credentials, if any, come from $JENKINS_USER and $JENKINS_TOKEN."""
    base = build_url.rstrip("/")
    listing = json.loads(fetch(f"{base}/api/json?tree=artifacts[relativePath]"))
    wanted = [a["relativePath"] for a in listing.get("artifacts", [])
              if a["relativePath"].endswith(".xml") and "junit" in a["relativePath"].lower()]
    if not wanted:
        raise PlanError(f"{build_url} archived no junit XML artifact")
    out: list[Path] = []
    for rel in wanted:
        target = into / rel.replace("/", "__")
        target.write_bytes(fetch(f"{base}/artifact/{urllib.parse.quote(rel)}"))
        out.append(target)
    return out


# --- the plan --------------------------------------------------------------------------------

def _pack(items: list[tuple[str, float]], target: float) -> list[list[tuple[str, float]]]:
    """First-fit decreasing under `target`, then rebalanced (longest first into the lightest
    shard) over the same number of shards when that keeps every multi-module shard inside
    the target."""
    ordered = sorted(items, key=lambda it: (-it[1], it[0]))
    shards: list[list[tuple[str, float]]] = []
    loads: list[float] = []
    for item in ordered:
        for i, load in enumerate(loads):
            if load + item[1] <= target:
                shards[i].append(item)
                loads[i] += item[1]
                break
        else:
            shards.append([item])
            loads.append(item[1])
    balanced = _spread(ordered, len(shards))
    if all(len(s) == 1 or sum(t for _, t in s) <= target for s in balanced):
        return balanced
    return shards


def _spread(ordered: list[tuple[str, float]], count: int) -> list[list[tuple[str, float]]]:
    """Longest first into the lightest shard. Ties go to the shard holding fewer modules, so an
    empty shard always wins over one that already holds a zero-second module: with `count` no
    larger than the number of items, no shard is left empty."""
    shards: list[list[tuple[str, float]]] = [[] for _ in range(count)]
    loads = [0.0] * count
    for item in ordered:
        i = min(range(count), key=lambda k: (loads[k], len(shards[k]), k))
        shards[i].append(item)
        loads[i] += item[1]
    return shards


def cut(module_seconds: Mapping[str, float], *, target: float | None,
        count: int | None, together: list[dict] | None = None) -> list[list[tuple[str, float]]]:
    """Whole-module shards of `module_seconds`. `count` (when set) wins over `target`.
    `together` groups modules that must share a shard."""
    units: dict[str, tuple[list[str], float]] = {}
    grouped: dict[str, int] = {}
    for gi, group in enumerate(together or []):
        for module in group["modules"]:
            if module in module_seconds:
                grouped[module] = gi
    for module, seconds in module_seconds.items():
        key = f"\0group{grouped[module]}" if module in grouped else module
        names, total = units.get(key, ([], 0.0))
        units[key] = ([*names, module], total + seconds)
    items = [(k, v[1]) for k, v in units.items()]
    if not items:
        return []
    if count is not None:
        packed = _spread(sorted(items, key=lambda it: (-it[1], it[0])), min(count, len(items)))
    else:
        assert target is not None
        packed = _pack(items, target)
    shards = []
    for shard in packed:
        if not shard:
            continue
        mods = sorted(m for key, _ in shard for m in units[key][0])
        shards.append([(m, module_seconds[m]) for m in mods])
    # Longest shard first, ties by first module: the numbering is stable for a given input.
    shards.sort(key=lambda s: (-sum(t for _, t in s), s[0][0]))
    return shards


# --- split modules ---------------------------------------------------------------------------
# A plan holds a module whole (the shard's `modules`) or, when one module is spread over several
# shards, by node: each of those shards lists the node ids it runs in `nodes`, and the selection's
# `node_seconds` holds the recorded seconds of every node of such a module. The selection's
# `module_seconds` keeps a module's aggregate either way (`ci/mutation.py` sums `node_seconds` for one it lacks). A plan with no `nodes` anywhere is the
# whole-module plan of 0.42 and reads as before.

def shard_nodes(shard: Mapping) -> list[str]:
    """The node ids of split modules a shard runs (empty for a shard of whole modules only)."""
    return list(shard.get("nodes", []))


def shard_modules(shard: Mapping) -> list[str]:
    """Every module a shard touches: its whole modules, then the modules its split nodes belong
    to, each once, in plan order."""
    seen: dict[str, None] = dict.fromkeys(shard.get("modules", []))
    for node in shard_nodes(shard):
        seen.setdefault(module_of(node))
    return list(seen)


# Node times are kept in a plan for a module above this share of the target (and for every module a
# plan splits), so a re-cut at a smaller target (`resolve_plan`) can split a module the plan holds
# whole. A module under it is never worth the bytes: it would fit any target worth setting.
RECUT_FLOOR_SHARE = 0.5


def module_node_seconds(node_seconds: Mapping[str, float]) -> dict[str, dict[str, float]]:
    """module -> {node id: seconds} of a selection's `node_seconds`."""
    out: dict[str, dict[str, float]] = {}
    for node, seconds in node_seconds.items():
        out.setdefault(module_of(node), {})[node] = seconds
    return out


def _node_chunks(seconds: Mapping[str, float], target: float) -> list[list[tuple[str, float]]]:
    """The nodes of a split module as the fewest chunks that each fit `target` (a node above it is
    a chunk of its own): longest node first into the lightest chunk, so a module spreads over as
    few shards as its time needs and not over every gap a cut leaves."""
    ordered = sorted(seconds.items(), key=lambda it: (-it[1], it[0]))
    count = max(1, math.ceil(sum(seconds.values()) / target))
    while True:
        chunks: list[list[tuple[str, float]]] = [[] for _ in range(count)]
        loads = [0.0] * count
        for item in ordered:
            i = min(range(count), key=lambda k: (loads[k], len(chunks[k]), k))
            chunks[i].append(item)
            loads[i] += item[1]
        if count >= len(ordered) or all(len(c) == 1 or load <= target
                                        for c, load in zip(chunks, loads)):
            return [c for c in chunks if c]
        count += 1


def cut_split(module_seconds: Mapping[str, float], node_seconds: Mapping[str, float], *,
              target: float, module_class: Callable[[str], str] | None = None,
              together: list[dict] | None = None) -> list[dict]:
    """Shards of `module_seconds` under `target`, in which a module recorded above the target is
    packed by node (`node_seconds`, at least two nodes, never one of a `together` group). A shard is
    {"modules": [(module, seconds)], "nodes": [(node, seconds)]}. When no module is split the cut
    is `cut`'s. When one is, items are packed per resource class (`module_class`), so a split
    module's nodes share shards only with modules of its class and an unsplit module keeps its
    own."""
    by_module = module_node_seconds(node_seconds)
    grouped = {m for g in together or [] for m in g["modules"]}
    split = {m for m, t in module_seconds.items()
             if t > target and m not in grouped and len(by_module.get(m, {})) >= 2}
    if not split:
        return [{"modules": shard, "nodes": []}
                for shard in cut(module_seconds, target=target, count=None, together=together)]
    # Whole units (a module, or a `together` group) and the nodes of the split modules, each
    # {key: (names, are_nodes, seconds)}, bucketed by resource class.
    buckets: dict[str, dict[str, tuple[list[str], bool, float]]] = {}

    def add(cls: str, key: str, names: list[str], are_nodes: bool, seconds: float) -> None:
        buckets.setdefault(cls, {})[key] = (names, are_nodes, seconds)

    group_of = {m: gi for gi, g in enumerate(together or []) for m in g["modules"]
                if m in module_seconds}
    members: dict[str, list[str]] = {}
    for module in module_seconds:
        if module not in split:
            members.setdefault(f"\0group{group_of[module]}" if module in group_of else module,
                               []).append(module)
    for key, names in members.items():
        add(module_class(names[0]) if module_class else "", key, names, False,
            sum(module_seconds[m] for m in names))
    for module in sorted(split):
        for i, chunk in enumerate(_node_chunks(by_module[module], target)):
            add(module_class(module) if module_class else "", f"{module}\0chunk{i}",
                [n for n, _ in chunk], True, sum(t for _, t in chunk))
    shards: list[dict] = []
    for cls in sorted(buckets):
        bucket = buckets[cls]
        for packed in _pack([(key, v[2]) for key, v in bucket.items()], target):
            picked = [bucket[key] for key, _ in packed]
            modules = sorted(m for names, are_nodes, _ in picked if not are_nodes for m in names)
            nodes = sorted(n for names, are_nodes, _ in picked if are_nodes for n in names)
            shards.append({"modules": [(m, module_seconds[m]) for m in modules],
                           "nodes": [(n, node_seconds[n]) for n in nodes]})
    shards.sort(key=lambda sh: (-sum(t for _, t in [*sh["modules"], *sh["nodes"]]),
                                (sh["modules"] or sh["nodes"])[0][0]))
    return shards


# --- classes ---------------------------------------------------------------------------------

PEAK_KEYS = {"memory_mb": "peak_memory_mb", "cpus": "peak_cpus"}


def shard_peaks(module_peaks: Mapping[str, Mapping[str, float]], modules: Iterable[str]) -> dict:
    """What a shard recorded: the largest peak memory (`peak_memory_mb`) and CPU (`peak_cpus`)
    any of its modules recorded in `module_peaks`, exactly as recorded: never rounded, so a peak
    a fraction above the light budget stays above it. A figure no module recorded is left out."""
    out: dict[str, float] = {}
    for module in modules:
        for key, field in PEAK_KEYS.items():
            value = module_peaks.get(module, {}).get(key)
            if value is not None:
                out[field] = max(out.get(field, 0.0), float(value))
    return out


def over_light_budget(peaks: Mapping[str, float]) -> bool:
    """True when a recorded peak (`peak_memory_mb`, `peak_cpus`) is above the light budget."""
    return any(peaks.get(field, 0.0) > LIGHT_BUDGET[key] for key, field in PEAK_KEYS.items())


def class_of(base: str, peaks: Mapping[str, float]) -> str:
    """The class of a shard of a selection whose base class is `base`: `heavy` when a recorded
    peak is above the light budget, else the base class."""
    return HEAVY if over_light_budget(peaks) else base


def class_problems(name: str, selection: Mapping, base: str, module_peaks: Mapping) -> list[str]:
    """What is wrong with the classes of one selection of a plan file: the selection's own class
    not `base`, a shard with no class or an unknown one, a shard's class that is not what its
    recorded peaks give (a `heavy` shard under the light budget, a shard over it that is not
    `heavy`), and peaks on a shard that are not the largest its modules recorded."""
    problems: list[str] = []
    if selection.get("class") != base:
        problems.append(f"{name}: class is {selection.get('class')!r}, want {base!r}")
    for shard in selection.get("shards", []):
        got = shard.get("class")
        if got is None:
            problems.append(f"{name}: shard {shard['id']} has no class")
            continue
        if got not in CLASSES:
            problems.append(f"{name}: shard {shard['id']} has class {got!r}, not one of "
                            f"{', '.join(CLASSES)}")
            continue
        recorded = shard_peaks(module_peaks, shard_modules(shard))
        have = {f: shard[f] for f in PEAK_KEYS.values() if f in shard}
        if have != recorded:
            problems.append(f"{name}: shard {shard['id']} records peaks {have}, its modules "
                            f"recorded {recorded}")
        want = class_of(base, recorded)
        if got != want:
            why = ("its recorded peaks are above the light budget" if want == HEAVY else
                   "its recorded peaks are within the light budget")
            problems.append(f"{name}: shard {shard['id']} has class {got!r}, want {want!r}: {why}")
    return problems


def _selection_shards(name: str, module_seconds: Mapping[str, float], *,
                      target: float | None, count: int | None,
                      module_peaks: Mapping[str, Mapping[str, float]] | None = None,
                      node_seconds: Mapping[str, float] | None = None) -> list[dict]:
    """The shards of one selection. With a target and the nodes' seconds a module above the target
    is cut by node (`cut_split`); an explicit count cuts whole modules."""
    base = SELECTIONS[name]["class"]
    peaks_of = module_peaks or {}
    if count is None and target is not None and node_seconds:
        shards = cut_split(
            module_seconds, node_seconds, target=target, together=INSEPARABLE[name],
            module_class=lambda m: class_of(base, shard_peaks(peaks_of, [m])))
    else:
        shards = [{"modules": shard, "nodes": []}
                  for shard in cut(module_seconds, target=target, count=count,
                                   together=INSEPARABLE[name])]
    width = max(2, len(str(len(shards))))
    out = []
    for i, shard in enumerate(shards, 1):
        modules = [m for m, _ in shard["modules"]]
        peaks = shard_peaks(peaks_of, [*modules, *dict.fromkeys(module_of(n) for n, _ in shard["nodes"])])
        entry = {
            "id": f"{name}-{i:0{width}d}",
            "class": class_of(base, peaks),
            "recorded_seconds": round(sum(t for _, t in [*shard["modules"], *shard["nodes"]]), 1),
            **peaks,
            "modules": modules,
        }
        if shard["nodes"]:
            entry["nodes"] = [n for n, _ in shard["nodes"]]
        out.append(entry)
    return out


def build_plan(nodes_by_selection: Mapping[str, list[str]], durations: Mapping[str, float], *,
               target: float | None, count: int | None,
               module_peaks: Mapping[str, Mapping[str, float]] | None = None) -> dict:
    selections: dict[str, dict] = {}
    floor = RECUT_FLOOR_SHARE * (target if target is not None else DEFAULT_TARGET_SECONDS)
    for name, spec in SELECTIONS.items():
        nodes = nodes_by_selection[name]
        module_seconds: dict[str, float] = {}
        seconds_of: dict[str, float] = {}
        for node in nodes:
            seconds_of[node] = round(durations.get(node, DEFAULT_NODE_SECONDS), 2)
            module_seconds[module_of(node)] = (module_seconds.get(module_of(node), 0.0)
                                               + durations.get(node, DEFAULT_NODE_SECONDS))
        # The cut starts from the figures the plan records, so a re-cut (`resolve_plan`) lands on
        # the same shards.
        recorded = {m: round(t, 2) for m, t in sorted(module_seconds.items())}
        node_seconds = {n: seconds_of[n] for n in sorted(seconds_of)
                        if recorded[module_of(n)] > floor}
        peaks = {m: dict(module_peaks[m]) for m in sorted(module_seconds)
                 if module_peaks and m in module_peaks}
        selection = {
            "marker": spec["marker"],
            "class": spec["class"],
            "label_parameter": spec["label_parameter"],
            "needs_docker_label": spec["needs_docker_label"],
            "inseparable": INSEPARABLE[name],
            # What a re-cut at another target or count starts from (`resolve_plan`).
            "module_seconds": recorded,
            # The recorded peak memory (MB) and CPUs of a module, when one was recorded.
            "module_peaks": peaks,
        }
        if node_seconds:
            # The seconds of each node of a module a target cuts by node, and of a module big
            # enough that a smaller target might (`RECUT_FLOOR_SHARE`).
            selection["node_seconds"] = node_seconds
        selection["shards"] = _selection_shards(
            name, recorded, target=target, count=count, module_peaks=peaks,
            node_seconds=node_seconds)
        selections[name] = selection
    return {
        "schema": SCHEMA,
        "regenerate": "ci/shard_plan.py --build-url <build url>",
        "generated_with": {
            "target_seconds": target,
            "count_override": count,
            "default_node_seconds": DEFAULT_NODE_SECONDS,
        },
        "e2e_gate_inseparable": INSEPARABLE_NOTE,
        "light_budget": dict(LIGHT_BUDGET),
        "lanes": {lane: {"class": cls} for lane, cls in LANES.items()},
        "selections": selections,
    }


def resolve_plan(plan: Mapping, env: Mapping[str, str]) -> dict:
    """The plan a build runs: `plan` itself when $SHARD_COUNT and $SHARD_TARGET_SECONDS ask for
    nothing or for the cut the plan was written with, else the same modules cut again over the
    recorded seconds per module (and, for a target, per node) the plan holds. Every caller (the
    stage list, each shard's own command) resolves with the same environment, so they agree on
    what shard `unit-02` is. A target cuts a module above it by node when the plan holds that
    module's node seconds, and keeps it whole when it does not."""
    if not (str(env.get(COUNT_ENV, "")).strip() or str(env.get(TARGET_ENV, "")).strip()):
        return dict(plan)
    target, count = resolve_limits(None, None, env)
    made = plan.get("generated_with", {})
    if (target, count) == (made.get("target_seconds"), made.get("count_override")):
        return dict(plan)
    out = dict(plan)
    out["generated_with"] = {**made, "target_seconds": target, "count_override": count}
    out["selections"] = {}
    for name, sel in plan["selections"].items():
        seconds = sel.get("module_seconds")
        if not seconds:
            raise PlanError(f"{name}: the plan holds no module_seconds to re-cut: regenerate it")
        out["selections"][name] = {
            **sel, "shards": _selection_shards(name, seconds, target=target, count=count,
                                               module_peaks=sel.get("module_peaks", {}),
                                               node_seconds=sel.get("node_seconds"))}
    return out


def emit_lines(plan: Mapping) -> list[str]:
    """One tab-separated line per shard, for the Jenkinsfile to read: id, selection, label
    parameter, needs a docker host (true/false), recorded seconds, class (the node-health check's
    class: light, docker or heavy)."""
    lines = []
    for name, sel in plan["selections"].items():
        for shard in sel["shards"]:
            lines.append("\t".join([shard["id"], name, sel["label_parameter"],
                                    "true" if sel["needs_docker_label"] else "false",
                                    f"{shard['recorded_seconds']:.1f}", shard["class"]]))
    return lines


def shard_spec(plan: Mapping, shard_id: str) -> list[str]:
    """What one shard runs, as lines: `marker=<-m expression>`, `docker=<true|false>`, then the
    paths of its whole modules and the node ids of the split modules it holds (a parameterised
    id as pytest takes it)."""
    for sel in plan["selections"].values():
        for shard in sel["shards"]:
            if shard["id"] == shard_id:
                return [f"marker={sel['marker']}",
                        f"docker={'true' if sel['needs_docker_label'] else 'false'}",
                        *shard["modules"], *shard_nodes(shard)]
    raise PlanError(f"no shard {shard_id!r} in the plan")


def dump_plan(plan: Mapping) -> str:
    return json.dumps(plan, indent=1, sort_keys=False) + "\n"


# --- the shard guard -------------------------------------------------------------------------

def budget_and_lane_problems(plan: Mapping, lanes: Mapping[str, str] | None = LANES) -> list[str]:
    """The plan's recorded light budget and, for the gate plan, its lanes' classes."""
    problems: list[str] = []
    if plan.get("light_budget") != LIGHT_BUDGET:
        problems.append(f"light_budget is {plan.get('light_budget')!r}, want {LIGHT_BUDGET!r}")
    if lanes is not None:
        got = {k: v.get("class") for k, v in plan.get("lanes", {}).items()}
        if got != dict(lanes):
            problems.append(f"lanes have classes {got}, want {dict(lanes)}")
    return problems


def _plan_target(plan: Mapping) -> float | None:
    """The target a plan was cut at, None when an explicit count cut it (no target to exceed)."""
    made = plan.get("generated_with") or {}
    return None if made.get("count_override") is not None else made.get("target_seconds")


def resolved_problems(plan: Mapping) -> list[str]:
    """The guard's checks that need no collection, for the plan a build resolves to
    (`resolve_plan`): `--emit` and `--shard` run them, so a target the environment sets is held
    to what the default is held to. A module or node placed in two shards, or a node beside its
    own whole module; a class `class_problems` refuses; and in target mode a node recorded above
    the target and a shard above it that is not that one node (`_split_problems`)."""
    problems = budget_and_lane_problems(plan)
    target = _plan_target(plan)
    for name, selection in plan.get("selections", {}).items():
        if name not in SELECTIONS:
            problems.append(f"{name}: the plan has a selection the gate does not run")
            continue
        problems.extend(class_problems(name, selection, SELECTIONS[name]["class"],
                                       selection.get("module_peaks", {})))
        homes: dict[str, list[str]] = {}
        split: dict[str, list[str]] = {}
        for shard in selection["shards"]:
            for module in shard["modules"]:
                homes.setdefault(module, []).append(shard["id"])
            for node in shard_nodes(shard):
                homes.setdefault(node, []).append(shard["id"])
                split.setdefault(module_of(node), []).append(shard["id"])
        for item, ids in sorted(homes.items()):
            if len(ids) > 1:
                problems.append(f"{name}: {item} is in {len(ids)} shards ({', '.join(ids)})")
        for module in sorted(set(split) & {m for m in homes if "::" not in m}):
            problems.append(f"{name}: module {module} is in shard {', '.join(homes[module])} "
                            f"whole and in shard {', '.join(sorted(set(split[module])))} by node")
        problems.extend(_split_problems(name, selection, split, target))
    return problems


def plan_problems(plan: Mapping, nodes_by_selection: Mapping[str, Iterable[str]]) -> list[str]:
    """What is wrong with `plan` against the collected node set of each selection: a
    collected node whose module is in no shard, a module in two shards (its nodes are in two
    shards), a planned module that collects nothing in the selection, and a group that names
    modules apart; for a module split across shards by node, a collected node in no shard or in
    two, a planned node that is no longer collected (the node set changed: regenerate the plan),
    and a shard that mixes a split module's nodes with a module of another resource class; in
    target mode, a node recorded above the target (nothing can split it) and a shard above it that
    is not that one node; a class that is missing, unknown or not what the shard's recorded peaks
    give (`class_problems`), and a light budget or lane class the plan records wrongly."""
    problems: list[str] = []
    selections = plan.get("selections", {})
    target = _plan_target(plan)
    problems.extend(budget_and_lane_problems(plan))
    for name in SELECTIONS:
        if name not in selections:
            problems.append(f"{name}: the plan has no such selection")
            continue
        problems.extend(class_problems(name, selections[name], SELECTIONS[name]["class"],
                                       selections[name].get("module_peaks", {})))
        homes: dict[str, list[str]] = {}
        node_homes: dict[str, list[str]] = {}
        for shard in selections[name]["shards"]:
            for module in shard["modules"]:
                homes.setdefault(module, []).append(shard["id"])
            for node in shard_nodes(shard):
                node_homes.setdefault(node, []).append(shard["id"])
        collected = sorted(set(nodes_by_selection[name]))
        collected_set = set(collected)
        seen_modules: set[str] = set()
        for node in collected:
            module = module_of(node)
            seen_modules.add(module)
            shards = [*homes.get(module, []), *node_homes.get(node, [])]
            if not shards:
                problems.append(f"{name}: collected node {node} is in no shard")
            elif len(shards) > 1:
                problems.append(f"{name}: collected node {node} is in {len(shards)} shards "
                                f"({', '.join(shards)})")
        split_homes: dict[str, list[str]] = {}
        for node, ids in node_homes.items():
            split_homes.setdefault(module_of(node), []).extend(ids)
            if node not in collected_set:
                problems.append(f"{name}: planned node {node} (shard {', '.join(ids)}) is no "
                                "longer collected in the selection: the node set of a split "
                                "module changed, regenerate the plan")
        for module in sorted({*homes, *split_homes} - seen_modules):
            problems.append(f"{name}: module {module} (shard "
                            f"{', '.join([*homes.get(module, []), *split_homes.get(module, [])])}) "
                            "collects no node of the selection: regenerate the plan")
        for group in selections[name].get("inseparable", []):
            apart = {tuple(homes.get(m, [])) for m in group["modules"]}
            if len(apart) > 1:
                problems.append(f"{name}: modules {group['modules']} must share a shard "
                                f"({group['reason']}) and do not")
        problems.extend(_split_problems(name, selections[name], split_homes, target))
    return problems


def _split_problems(name: str, selection: Mapping, split_modules: Mapping[str, list[str]],
                    target: float | None) -> list[str]:
    """The checks of a plan that cuts by node: the resource class a split module's shards share,
    and (in target mode) a node or shard recorded above the target."""
    problems: list[str] = []
    base = SELECTIONS[name]["class"]
    peaks = selection.get("module_peaks", {})

    def module_class(module: str) -> str:
        return class_of(base, shard_peaks(peaks, [module]))

    for shard in selection["shards"]:
        if not shard_nodes(shard):
            continue
        classes = {m: module_class(m) for m in shard_modules(shard)}
        if len(set(classes.values())) > 1:
            problems.append(f"{name}: shard {shard['id']} mixes resource classes "
                            f"{dict(sorted(classes.items()))}: a split module's nodes belong in "
                            "shards of its own class")
    if target is None:
        return problems
    seconds = selection.get("node_seconds", {})
    over = {n for n, t in seconds.items() if t > target}
    for node in sorted(over):
        problems.append(f"{name}: node {node} is recorded at {seconds[node]:.1f} s, above the "
                        f"{target:g} s target, and a node cannot be split")
    for shard in selection["shards"]:
        if shard["recorded_seconds"] <= target + 0.05:
            continue
        if not shard["modules"] and len(shard_nodes(shard)) == 1 and shard_nodes(shard)[0] in over:
            continue
        held = ", ".join([*shard["modules"], *shard_nodes(shard)][:3])
        problems.append(f"{name}: shard {shard['id']} records {shard['recorded_seconds']:.1f} s, "
                        f"above the {target:g} s target ({held}): a module above the target is "
                        "cut by node, from node seconds the plan holds only for a module above "
                        f"{RECUT_FLOOR_SHARE:g} of the target it was built at: regenerate the "
                        f"plan (--target-seconds {target:g})")
    return problems


# --- collection ------------------------------------------------------------------------------

def collect_markers() -> dict[str, list[str]]:
    """Node id -> the marker names it carries, from one `pytest --collect-only` session
    (the plugin is tests/tier_dump.py)."""
    fd, dump = tempfile.mkstemp(prefix="shard-plan-collect-", suffix=".json")
    os.close(fd)
    env = dict(os.environ)
    env["RALPHD_TIER_DUMP"] = dump
    env["PYTHONPATH"] = os.pathsep.join(
        [str(MARKERS_PLUGIN_DIR)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "--collect-only", "-p", "tier_dump",
             "-p", "no:cacheprovider"],
            cwd=REPO_ROOT, capture_output=True, text=True, env=env, timeout=900)
        if proc.returncode not in (0, 5) or not Path(dump).stat().st_size:
            raise PlanError(f"collect-only failed ({proc.returncode}):\n{proc.stdout[-2000:]}"
                            f"\n{proc.stderr[-1000:]}")
        return json.loads(Path(dump).read_text(encoding="utf-8"))
    finally:
        Path(dump).unlink(missing_ok=True)


def select_nodes(membership: Mapping[str, Iterable[str]]) -> dict[str, list[str]]:
    """The node ids each selection's `pytest -m` expression picks, from the markers the
    collection saw."""
    out: dict[str, list[str]] = {}
    for name, spec in SELECTIONS.items():
        need = {m.strip() for m in spec["marker"].split(" and ")}
        out[name] = sorted(n for n, marks in membership.items() if need <= set(marks))
    return out


# --- command line ----------------------------------------------------------------------------

def resolve_limits(target_arg: float | None, count_arg: int | None,
                   env: Mapping[str, str]) -> tuple[float | None, int | None]:
    """(target seconds, explicit count): a flag beats the environment, and an explicit count
    beats the target. Exactly one of the two comes back set."""
    def number(raw: str | None, label: str) -> float | None:
        if raw is None or not str(raw).strip():
            return None
        try:
            value = float(raw)
        except ValueError as exc:
            raise PlanError(f"{label} is not a number: {raw!r}") from exc
        if not math.isfinite(value) or value <= 0:
            raise PlanError(f"{label} must be a positive number: {raw!r}")
        return value

    count = number(count_arg if count_arg is not None else env.get(COUNT_ENV), "shard count")
    if count is not None:
        if count != int(count):
            raise PlanError(f"shard count must be a whole number: {count}")
        return None, int(count)
    target = number(target_arg if target_arg is not None else env.get(TARGET_ENV),
                    "target seconds")
    return (DEFAULT_TARGET_SECONDS if target is None else target), None


def read_peaks(path: Path) -> dict[str, dict[str, float]]:
    """A recorded-peaks file: module -> {"memory_mb": N, "cpus": N} (either figure may be left
    out). A figure that is not a non-negative number is refused."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise PlanError(f"{path}: expected an object of module -> peaks")
    out: dict[str, dict[str, float]] = {}
    for module, figures in raw.items():
        if not isinstance(figures, dict) or not set(figures) <= set(PEAK_KEYS) or not figures:
            raise PlanError(f"{path}: {module}: peaks are {', '.join(PEAK_KEYS)} only")
        for key, value in figures.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                raise PlanError(f"{path}: {module}: {key} must be a non-negative number")
        out[module] = {k: float(v) for k, v in figures.items()}
    return out


def recorded_peaks(plan_file: Path, extra: Path | None) -> dict[str, dict[str, float]]:
    """The peaks a regenerated plan carries: those the plan at `plan_file` holds, then `extra`."""
    out: dict[str, dict[str, float]] = {}
    if plan_file.exists():
        old = json.loads(plan_file.read_text(encoding="utf-8"))
        for sel in old.get("selections", {}).values():
            for module, figures in sel.get("module_peaks", {}).items():
                out[module] = dict(figures)
    if extra is not None:
        for module, figures in read_peaks(extra).items():
            out[module] = {**out.get(module, {}), **figures}
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--build-url", help="a Jenkins build URL whose archived junit XML gives the durations")
    ap.add_argument("--junit", nargs="+", type=Path, help="junit XML files or directories")
    ap.add_argument("--target-seconds", type=float,
                    help=f"recorded seconds per shard (default {DEFAULT_TARGET_SECONDS:g}, "
                         f"or ${TARGET_ENV})")
    ap.add_argument("--shards", type=int,
                    help=f"an explicit shard count per selection; beats the target (or ${COUNT_ENV})")
    ap.add_argument("--peaks", type=Path,
                    help="a JSON file {module: {\"memory_mb\": N, \"cpus\": N}} of recorded peaks, "
                         "merged over the ones the plan already holds (they decide `heavy`)")
    ap.add_argument("--out", type=Path, default=PLAN_FILE)
    ap.add_argument("--emit", action="store_true",
                    help="print one line per shard of the plan this environment resolves to")
    ap.add_argument("--shard", metavar="ID",
                    help="print the marker, docker flag and modules of one shard and exit")
    ap.add_argument("--check", action="store_true",
                    help="run the shard guard on --out against a real collection and exit")
    args = ap.parse_args(argv)
    try:
        if args.emit or args.shard:
            plan = resolve_plan(json.loads(args.out.read_text(encoding="utf-8")), os.environ)
            problems = resolved_problems(plan)
            if problems:
                for p in problems[:50]:
                    print(p, file=sys.stderr)
                print(f"{len(problems)} problem(s) in the plan this environment resolves to "
                      f"(target {plan['generated_with'].get('target_seconds')}, count "
                      f"{plan['generated_with'].get('count_override')})", file=sys.stderr)
                return 1
            for line in (emit_lines(plan) if args.emit else shard_spec(plan, args.shard)):
                print(line)
            return 0
        membership = collect_markers()
        nodes = select_nodes(membership)
        if args.check:
            # the plan this environment resolves to: a target or count it sets is checked as the
            # plan's own is
            plan = resolve_plan(json.loads(args.out.read_text(encoding="utf-8")), os.environ)
            problems = plan_problems(plan, nodes)
            for p in problems[:50]:
                print(p, file=sys.stderr)
            print(f"{len(problems)} problem(s)", file=sys.stderr)
            return 1 if problems else 0
        target, count = resolve_limits(args.target_seconds, args.shards, os.environ)
        modules = {module_of(n) for n in membership}
        with tempfile.TemporaryDirectory(prefix="shard-plan-junit-") as tmp:
            if args.build_url:
                paths = fetch_build_junit(args.build_url, Path(tmp))
            elif args.junit:
                paths = args.junit
            else:
                raise PlanError("give --build-url or --junit (durations come from a build's junit)")
            durations, unmatched = read_junit(paths, modules)
        plan = build_plan(nodes, durations, target=target, count=count,
                          module_peaks=recorded_peaks(args.out, args.peaks))
        problems = plan_problems(plan, nodes)
        if problems:
            raise PlanError("the plan just built fails its own guard:\n" + "\n".join(problems[:20]))
        args.out.write_text(dump_plan(plan), encoding="utf-8")
        for name, sel in plan["selections"].items():
            total = sum(s["recorded_seconds"] for s in sel["shards"])
            print(f"{name}: {len(sel['shards'])} shards over "
                  f"{sum(len(s['modules']) for s in sel['shards'])} modules, "
                  f"{total:.0f} s recorded", file=sys.stderr)
        print(f"{len(durations)} durations read, {unmatched} testcase records unmatched",
              file=sys.stderr)
        return 0
    except PlanError as exc:
        print(f"shard_plan: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
