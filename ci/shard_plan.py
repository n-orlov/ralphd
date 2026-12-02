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

A module is never split: a shard holds whole modules, so a module longer than the target is a
shard on its own. With a target, no shard's recorded time exceeds it unless the shard is one
module. Modules are placed longest first, then rebalanced over the same number of shards when
that stays inside the same bound.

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
#          whether the shards need a docker host)
SELECTIONS: dict[str, dict] = {
    "unit": {"marker": "unit", "label_parameter": "AGENT_LABEL", "needs_docker_label": False},
    "component": {"marker": "component", "label_parameter": "AGENT_LABEL",
                  "needs_docker_label": False},
    "e2e-gate": {"marker": "e2e and gate", "label_parameter": "DOCKER_AGENT_LABEL",
                 "needs_docker_label": True},
}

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


def _selection_shards(name: str, module_seconds: Mapping[str, float], *,
                      target: float | None, count: int | None) -> list[dict]:
    shards = cut(module_seconds, target=target, count=count, together=INSEPARABLE[name])
    width = max(2, len(str(len(shards))))
    return [{
        "id": f"{name}-{i:0{width}d}",
        "recorded_seconds": round(sum(t for _, t in shard), 1),
        "modules": [m for m, _ in shard],
    } for i, shard in enumerate(shards, 1)]


def build_plan(nodes_by_selection: Mapping[str, list[str]], durations: Mapping[str, float], *,
               target: float | None, count: int | None) -> dict:
    selections: dict[str, dict] = {}
    for name, spec in SELECTIONS.items():
        nodes = nodes_by_selection[name]
        module_seconds: dict[str, float] = {}
        for node in nodes:
            module_seconds[module_of(node)] = (module_seconds.get(module_of(node), 0.0)
                                               + durations.get(node, DEFAULT_NODE_SECONDS))
        selections[name] = {
            "marker": spec["marker"],
            "label_parameter": spec["label_parameter"],
            "needs_docker_label": spec["needs_docker_label"],
            "inseparable": INSEPARABLE[name],
            # What a re-cut at another target or count starts from (`resolve_plan`).
            "module_seconds": {m: round(t, 2) for m, t in sorted(module_seconds.items())},
            "shards": _selection_shards(name, module_seconds, target=target, count=count),
        }
    return {
        "schema": SCHEMA,
        "regenerate": "ci/shard_plan.py --build-url <build url>",
        "generated_with": {
            "target_seconds": target,
            "count_override": count,
            "default_node_seconds": DEFAULT_NODE_SECONDS,
        },
        "e2e_gate_inseparable": INSEPARABLE_NOTE,
        "selections": selections,
    }


def resolve_plan(plan: Mapping, env: Mapping[str, str]) -> dict:
    """The plan a build runs: `plan` itself when $SHARD_COUNT and $SHARD_TARGET_SECONDS ask for
    nothing or for the cut the plan was written with, else the same modules cut again over the
    recorded seconds per module the plan holds. Every caller (the stage list, each shard's own
    command) resolves with the same environment, so they agree on what shard `unit-02` is."""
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
            **sel, "shards": _selection_shards(name, seconds, target=target, count=count)}
    return out


def emit_lines(plan: Mapping) -> list[str]:
    """One tab-separated line per shard, for the Jenkinsfile to read: id, selection, label
    parameter, needs a docker host (true/false), recorded seconds."""
    lines = []
    for name, sel in plan["selections"].items():
        for shard in sel["shards"]:
            lines.append("\t".join([shard["id"], name, sel["label_parameter"],
                                    "true" if sel["needs_docker_label"] else "false",
                                    f"{shard['recorded_seconds']:.1f}"]))
    return lines


def shard_spec(plan: Mapping, shard_id: str) -> list[str]:
    """What one shard runs, as lines: `marker=<-m expression>`, `docker=<true|false>`, then its
    module paths."""
    for sel in plan["selections"].values():
        for shard in sel["shards"]:
            if shard["id"] == shard_id:
                return [f"marker={sel['marker']}",
                        f"docker={'true' if sel['needs_docker_label'] else 'false'}",
                        *shard["modules"]]
    raise PlanError(f"no shard {shard_id!r} in the plan")


def dump_plan(plan: Mapping) -> str:
    return json.dumps(plan, indent=1, sort_keys=False) + "\n"


# --- the shard guard -------------------------------------------------------------------------

def plan_problems(plan: Mapping, nodes_by_selection: Mapping[str, Iterable[str]]) -> list[str]:
    """What is wrong with `plan` against the collected node set of each selection: a
    collected node whose module is in no shard, a module in two shards (its nodes are in two
    shards), a planned module that collects nothing in the selection, and a group that names
    modules apart."""
    problems: list[str] = []
    selections = plan.get("selections", {})
    for name in SELECTIONS:
        if name not in selections:
            problems.append(f"{name}: the plan has no such selection")
            continue
        homes: dict[str, list[str]] = {}
        for shard in selections[name]["shards"]:
            for module in shard["modules"]:
                homes.setdefault(module, []).append(shard["id"])
        nodes = sorted(set(nodes_by_selection[name]))
        seen_modules: set[str] = set()
        for node in nodes:
            module = module_of(node)
            seen_modules.add(module)
            shards = homes.get(module, [])
            if not shards:
                problems.append(f"{name}: collected node {node} is in no shard")
            elif len(shards) > 1:
                problems.append(f"{name}: collected node {node} is in {len(shards)} shards "
                                f"({', '.join(shards)})")
        for module in sorted(set(homes) - seen_modules):
            problems.append(f"{name}: module {module} (shard {', '.join(homes[module])}) "
                            "collects no node of the selection: regenerate the plan")
        for group in selections[name].get("inseparable", []):
            apart = {tuple(homes.get(m, [])) for m in group["modules"]}
            if len(apart) > 1:
                problems.append(f"{name}: modules {group['modules']} must share a shard "
                                f"({group['reason']}) and do not")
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


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--build-url", help="a Jenkins build URL whose archived junit XML gives the durations")
    ap.add_argument("--junit", nargs="+", type=Path, help="junit XML files or directories")
    ap.add_argument("--target-seconds", type=float,
                    help=f"recorded seconds per shard (default {DEFAULT_TARGET_SECONDS:g}, "
                         f"or ${TARGET_ENV})")
    ap.add_argument("--shards", type=int,
                    help=f"an explicit shard count per selection; beats the target (or ${COUNT_ENV})")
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
            for line in (emit_lines(plan) if args.emit else shard_spec(plan, args.shard)):
                print(line)
            return 0
        membership = collect_markers()
        nodes = select_nodes(membership)
        if args.check:
            plan = json.loads(args.out.read_text(encoding="utf-8"))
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
        plan = build_plan(nodes, durations, target=target, count=count)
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
