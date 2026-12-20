#!/usr/bin/env python3
"""The extended shard plan: what the full matrix (EXTENDED, the nightly) runs on top of the gate.

The gate is a subset of full. Its shards (ci/shard-plan.json: unit, component, `e2e and gate`) and
the browser gate lane stay as they are. The extended shards are the COMPLEMENT: every e2e or
browser node the gate does not run, cut into whole-module shards that run side by side on any
worker the label parameter names. Full proof is the gate's shards plus these.

    ci/extended_plan.py --emit                      # one tab-separated line per shard (the Jenkinsfile)
    ci/extended_plan.py --shard <id>                # what one shard runs (ci/jenkins-tier.sh extended)
    ci/extended_plan.py --check                     # the guard, against `pytest --collect-only`
    ci/extended_plan.py --build-url <url>           # re-cut from a build's archived junit seconds
    ci/extended_plan.py --junit <dir-or-file> ...   # the same, from local junit XML

A selection is one marker expression, the image and label parameter its shards use, and the
resources of a shard (cpus, memory, shm, pids, minutes), and optionally its own `target_seconds`
(else the plan's). Resources are data: a bigger or smaller
worker is a plan edit (or a re-cut), never a Jenkinsfile edit. The label itself is never in the
plan, only the NAME of the Jenkins parameter that carries it (EXTENDED_AGENT_LABEL).

A shard with `l2: true` holds a module that builds an L2 stack (the harness named in its source, about
8 GB of sibling containers outside the lane's own cgroup). Those shards are cut apart from the
rest so the Jenkinsfile can serialise them per node (the `ralphd-l2-<node>` lock) while the
job-container-only shards run free. A module is never split between shards.

A shard's `placement` is the class of worker it asks for, never a node: `extended` (the default,
the selection's label parameter) or `gate` (the gate's own label of the same kind, DOCKER_AGENT_LABEL
for a docker shard, AGENT_LABEL otherwise). The plan's top-level `placement` maps a module to a
class other than `extended`; a re-cut keeps that map and cuts each class apart, so a shard never
mixes classes. The Jenkinsfile prepares a wheelhouse for each class in use, so the architectures
follow from the classes and EXTENDED_ARCHES stays empty.

Stdlib only. The guard (`plan_problems`) is run on the real tree by
tests/component/docs/test_extended_plan.py.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shard_plan as sp  # noqa: E402

REPO_ROOT = sp.REPO_ROOT
PLAN_FILE = REPO_ROOT / "ci" / "extended-plan.json"
SCHEMA = 1
DEFAULT_TARGET_SECONDS = 900.0

# name -> what the selection is. `marker` is the `pytest -m` expression of its shards.
SELECTIONS: dict[str, dict] = {
    "e2e-ext": {
        "marker": "e2e and not gate and not browser",
        "label_parameter": "EXTENDED_AGENT_LABEL",
        "docker": True,
        "class": "docker",
        "image": "docker-tier",
        "io": "heavy-io",
        "resources": {"cpus": 3, "memory": "6g", "shm": "", "pids": 4096, "minutes": 55},
    },
    "browser-ext": {
        "marker": "browser and not gate",
        "label_parameter": "EXTENDED_AGENT_LABEL",
        "docker": False,
        "class": "light",
        "image": "browser",
        "io": "latency-sensitive",
        "resources": {"cpus": 3, "memory": "6g", "shm": "1g", "pids": 4096, "minutes": 55},
        # a browser module's tests are short and its setup is a page, not an image: cut finer, so
        # the hub's modules run side by side instead of one long shard
        "target_seconds": 500.0,
    },
}

# What the gate runs, as marker expressions (the gate plan's `e2e and gate` and the browser gate
# lane's `e2e and browser and gate`). A node any of these picks is the gate's, never extended.
GATE_EXPRESSIONS = ("e2e and gate", "e2e and browser and gate")
# Nodes the full matrix is responsible for: anything the e2e or browser markers name.
FULL_MARKERS = ("e2e", "browser")


# A selection's IO class, never a node: `heavy-io` shards drive a docker host (they build or run
# sibling containers whose disk traffic no lane cgroup caps), `latency-sensitive` shards drive a
# browser whose waits break under IO stalls. On any node the Jenkinsfile never runs the two side by
# side (the per-node `ralphd-io-<node>-<slot>` locks); heavy-io shards still share a node freely.
IO_CLASSES = ("heavy-io", "latency-sensitive")

# The worker classes a shard can ask for. `extended` is the selection's label parameter.
PLACEMENTS = ("extended", "gate")
DEFAULT_PLACEMENT = "extended"

# A module whose source names one of these builds an L2 stack (the session fixture or the harness).
L2_SOURCE_MARKERS = ("l2_stack", "ralphd.testing.l2", "ralphd.testing import l2")


class PlanError(sp.PlanError):
    pass


def matches(expression: str, marks: Iterable[str]) -> bool:
    """`pytest -m` for the only shapes this plan uses: names joined by `and`, `not` in front."""
    marks = set(marks)
    for term in (t.strip() for t in expression.split(" and ")):
        if term.startswith("not "):
            if term[4:].strip() in marks:
                return False
        elif term not in marks:
            return False
    return True


def select_nodes(membership: Mapping[str, Iterable[str]]) -> dict[str, list[str]]:
    return {name: sorted(n for n, marks in membership.items() if matches(spec["marker"], marks))
            for name, spec in SELECTIONS.items()}


def uses_l2_stack(module: str, root: Path = REPO_ROOT) -> bool:
    path = root / module
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8")
    return any(marker in text for marker in L2_SOURCE_MARKERS)


def placement_of(plan: Mapping, module: str) -> str:
    """The worker class the plan's `placement` map gives a module (`extended` when unmapped)."""
    return plan.get("placement", {}).get(module, DEFAULT_PLACEMENT)


def build_plan(nodes_by_selection: Mapping[str, list[str]], seconds: Mapping[str, float], *,
               target: float = DEFAULT_TARGET_SECONDS, source: str, root: Path = REPO_ROOT,
               placement: Mapping[str, str] | None = None,
               module_peaks: Mapping[str, Mapping[str, float]] | None = None) -> dict:
    placement = dict(placement or {})
    module_peaks = dict(module_peaks or {})
    selections: dict = {}
    for name, spec in SELECTIONS.items():
        modules = sorted({sp.module_of(n) for n in nodes_by_selection[name]})
        shards: list[dict] = []
        for l2 in (True, False):
            for where in PLACEMENTS:
                group = {m: seconds.get(m, sp.DEFAULT_NODE_SECONDS) for m in modules
                         if uses_l2_stack(m, root) is l2
                         and placement.get(m, DEFAULT_PLACEMENT) == where}
                for shard in sp.cut(group, target=spec.get("target_seconds", target), count=None):
                    shards.append({"l2": l2, "placement": where,
                                   "recorded_seconds": round(sum(t for _, t in shard), 1),
                                   "modules": [m for m, _ in shard]})
        width = max(2, len(str(len(shards))))
        for i, shard in enumerate(shards, 1):
            shard["id"] = f"{name}-{i:0{width}d}"
        selections[name] = {**spec, "shards": [
            {"id": s["id"], "class": sp.class_of(spec["class"], peaks),
             "l2": s["l2"],
             **({"placement": s["placement"]} if s["placement"] != DEFAULT_PLACEMENT else {}),
             "recorded_seconds": s["recorded_seconds"], **peaks, "modules": s["modules"]}
            for s in shards
            for peaks in [sp.shard_peaks(module_peaks, s["modules"])]]}
    plan = {"schema": SCHEMA, "target_seconds": target, "seconds_source": source,
            "module_seconds": {m: round(t, 1) for m, t in sorted(seconds.items())}}
    if placement:
        plan["placement"] = dict(sorted(placement.items()))
    # The recorded peak memory (MB) and CPUs of a module, when one was recorded: they decide
    # which shards are `heavy`.
    plan["module_peaks"] = {m: dict(p) for m, p in sorted(module_peaks.items())}
    plan["light_budget"] = dict(sp.LIGHT_BUDGET)
    plan["selections"] = selections
    return plan


def emit_lines(plan: Mapping) -> list[str]:
    """id, selection, label parameter, docker, seconds, l2, image, cpus, memory, shm, pids, minutes,
    placement (the worker class: `extended` or `gate`), io (the selection's IO class), class (light,
    docker or heavy: the node-health check's class)."""
    out = []
    for name, sel in plan["selections"].items():
        r = sel["resources"]
        for s in sel["shards"]:
            out.append("\t".join([
                s["id"], name, sel["label_parameter"], "true" if sel["docker"] else "false",
                str(s["recorded_seconds"]), "true" if s["l2"] else "false", sel["image"],
                str(r["cpus"]), str(r["memory"]), str(r.get("shm") or "-"), str(r["pids"]),
                str(r["minutes"]), s.get("placement", DEFAULT_PLACEMENT), sel["io"], s["class"]]))
    return out


def shard_spec(plan: Mapping, shard_id: str) -> list[str]:
    """What ci/jenkins-tier.sh runs: `marker=`, `docker=`, then one module path per line."""
    for sel in plan["selections"].values():
        for s in sel["shards"]:
            if s["id"] == shard_id:
                return [f"marker={sel['marker']}", f"docker={'true' if sel['docker'] else 'false'}",
                        *s["modules"]]
    raise PlanError(f"no shard {shard_id!r} in the extended plan")


def plan_problems(plan: Mapping, membership: Mapping[str, Iterable[str]],
                  gate_plan: Mapping, root: Path = REPO_ROOT) -> list[str]:
    """What is wrong with the extended plan against a collection and the gate plan:
      * a full node (e2e or browser) that no gate shard and no extended shard runs, or that both run;
      * an extended module that is in two shards, or collects nothing in its selection (a module a
        plan cuts by node lists each node, `nodes`, in exactly one shard);
      * a gate-plan module whose shard marker picks a node the extended plan also picks;
      * a shard whose `l2` flag disagrees with its modules (an L2 module outside the lock);
      * a placement that is not a known worker class, a shard whose placement disagrees with the
        plan's `placement` map for one of its modules, or a mapped module that is in no shard;
      * an IO class that is not known or disagrees with the selection's (a docker selection is
        heavy-io, a browser one latency-sensitive);
      * a class that is missing, unknown or not what a shard's recorded peaks give (`docker` for
        a selection that drives a docker host, `light` for the rest, `heavy` over the light
        budget), and a light budget the plan records wrongly."""
    problems: list[str] = sp.budget_and_lane_problems(plan, None)
    selections = plan.get("selections", {})
    homes: dict[str, dict[str, list[str]]] = {}
    node_homes: dict[str, dict[str, list[str]]] = {}
    for name in SELECTIONS:
        if name not in selections:
            problems.append(f"{name}: the plan has no such selection")
            continue
        homes[name], node_homes[name] = {}, {}
        for s in selections[name]["shards"]:
            for module in s["modules"]:
                homes[name].setdefault(module, []).append(s["id"])
            for node in sp.shard_nodes(s):
                node_homes[name].setdefault(node, []).append(s["id"])
            for module in sp.shard_modules(s):
                if uses_l2_stack(module, root) != bool(s["l2"]):
                    problems.append(f"{name}: shard {s['id']} has l2={s['l2']} but module "
                                    f"{module} {'uses' if uses_l2_stack(module, root) else 'does not use'} "
                                    "an L2 stack")
        for s in selections[name]["shards"]:
            where = s.get("placement", DEFAULT_PLACEMENT)
            if where not in PLACEMENTS:
                problems.append(f"{name}: shard {s['id']} asks for placement {where!r}, "
                                f"not one of {', '.join(PLACEMENTS)}")
            for module in sp.shard_modules(s):
                if placement_of(plan, module) != where:
                    problems.append(f"{name}: shard {s['id']} has placement {where!r} but the "
                                    f"plan places module {module} on {placement_of(plan, module)!r}")
        problems.extend(sp.class_problems(name, selections[name], SELECTIONS[name]["class"],
                                          plan.get("module_peaks", {})))
        io = selections[name].get("io")
        if io not in IO_CLASSES:
            problems.append(f"{name}: io class {io!r} is not one of {', '.join(IO_CLASSES)}")
        elif io != SELECTIONS[name]["io"]:
            problems.append(f"{name}: io class is {io!r}, want {SELECTIONS[name]['io']!r} "
                            "(docker shards are heavy-io, browser shards latency-sensitive)")
        if selections[name].get("marker") != SELECTIONS[name]["marker"]:
            problems.append(f"{name}: marker is {selections[name].get('marker')!r}, "
                            f"want {SELECTIONS[name]['marker']!r}")
    if problems and any("no such selection" in p for p in problems):
        return problems
    planned = {m for sel in selections.values() for s in sel["shards"] for m in sp.shard_modules(s)}
    for module, where in sorted(plan.get("placement", {}).items()):
        if where not in PLACEMENTS:
            problems.append(f"placement: module {module} is placed on {where!r}, "
                            f"not one of {', '.join(PLACEMENTS)}")
        if module not in planned:
            problems.append(f"placement: module {module} is in no extended shard")
    gate_shards = [s for sel in gate_plan["selections"].values() if sel["marker"] == "e2e and gate"
                   for s in sel["shards"]]
    gate_modules = {m for s in gate_shards for m in s["modules"]}
    gate_nodes = {n for s in gate_shards for n in sp.shard_nodes(s)}
    seen: dict[str, set[str]] = {name: set() for name in SELECTIONS}
    seen_nodes: dict[str, set[str]] = {name: set() for name in SELECTIONS}
    for node, marks in sorted(membership.items()):
        marks = set(marks)
        if not marks & set(FULL_MARKERS):
            continue
        module = sp.module_of(node)
        gate = any(matches(e, marks) for e in GATE_EXPRESSIONS)
        ext = [n for n, spec in SELECTIONS.items() if matches(spec["marker"], marks)]
        if gate and ext:
            problems.append(f"{node}: run by the gate and by extended {ext}")
        elif not gate and not ext:
            problems.append(f"{node}: run by neither the gate nor an extended shard")
        elif gate and module not in gate_modules and node not in gate_nodes:
            problems.append(f"{node}: a gate node whose module is in no gate shard")
        for name in ext:
            seen[name].add(module)
            seen_nodes[name].add(node)
            # A node sits in a shard by its module (a whole module) or by its own id (a split one).
            shards = [*homes.get(name, {}).get(module, []), *node_homes.get(name, {}).get(node, [])]
            if not shards:
                problems.append(f"{name}: collected node {node} is in no shard")
            elif len(shards) > 1:
                problems.append(f"{name}: collected node {node} is in {len(shards)} shards "
                                f"({', '.join(shards)})")
    for name, by_module in homes.items():
        split_modules: dict[str, list[str]] = {}
        for node, ids in node_homes[name].items():
            split_modules.setdefault(sp.module_of(node), []).extend(ids)
            if node not in seen_nodes[name]:
                problems.append(f"{name}: node {node} (shard {', '.join(ids)}) is not collected "
                                "in the selection: regenerate the plan")
        for module in sorted({*by_module, *split_modules} - seen[name]):
            ids = [*by_module.get(module, []), *split_modules.get(module, [])]
            problems.append(f"{name}: module {module} (shard {', '.join(ids)}) "
                            "collects no node of the selection: regenerate the plan")
    return problems


def dump_plan(plan: Mapping) -> str:
    return json.dumps(plan, indent=1, sort_keys=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--build-url")
    ap.add_argument("--junit", nargs="+", type=Path)
    ap.add_argument("--target-seconds", type=float, default=None)
    ap.add_argument("--peaks", type=Path,
                    help="a JSON file {module: {\"memory_mb\": N, \"cpus\": N}} of recorded peaks, "
                         "merged over the ones the plan already holds (they decide `heavy`)")
    ap.add_argument("--out", type=Path, default=PLAN_FILE)
    ap.add_argument("--plan", type=Path, default=PLAN_FILE)
    ap.add_argument("--emit", action="store_true")
    ap.add_argument("--shard", metavar="ID")
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args(argv)
    try:
        if args.emit or args.shard:
            plan = json.loads(args.plan.read_text(encoding="utf-8"))
            if args.shard:
                print("\n".join(shard_spec(plan, args.shard)))
            else:
                print("\n".join(emit_lines(plan)))
            return 0
        if args.check:
            plan = json.loads(args.plan.read_text(encoding="utf-8"))
            gate = json.loads(sp.PLAN_FILE.read_text(encoding="utf-8"))
            problems = plan_problems(plan, sp.collect_markers(), gate)
            for p in problems:
                print(p)
            print("extended plan: ok" if not problems else f"extended plan: {len(problems)} problem(s)")
            return 1 if problems else 0
        membership = sp.collect_markers()
        nodes = select_nodes(membership)
        modules = {sp.module_of(n) for ns in nodes.values() for n in ns}
        old = json.loads(args.plan.read_text(encoding="utf-8")) if args.plan.exists() else {}
        seconds = dict(old.get("module_seconds", {}))
        source = old.get("seconds_source", "none")
        if args.build_url or args.junit:
            import tempfile
            paths: list[Path] = []
            with tempfile.TemporaryDirectory() as tmp:
                if args.build_url:
                    paths += sp.fetch_build_junit(args.build_url, Path(tmp))
                for p in args.junit or []:
                    paths += sorted(p.glob("*.xml")) if p.is_dir() else [p]
                recorded, _ = sp.read_junit(paths, modules)
            per_module: dict[str, float] = {}
            for node, secs in recorded.items():
                per_module[sp.module_of(node)] = per_module.get(sp.module_of(node), 0.0) + secs
            seconds.update(per_module)
            source = args.build_url or "local junit"
        peaks = {m: dict(f) for m, f in old.get("module_peaks", {}).items()}
        if args.peaks:
            for module, figures in sp.read_peaks(args.peaks).items():
                peaks[module] = {**peaks.get(module, {}), **figures}
        plan = build_plan(nodes, seconds, target=args.target_seconds or DEFAULT_TARGET_SECONDS,
                          source=source, placement=old.get("placement", {}), module_peaks=peaks)
        args.out.write_text(dump_plan(plan), encoding="utf-8")
        print(f"wrote {args.out}: " + ", ".join(
            f"{n} {len(s['shards'])} shards" for n, s in plan["selections"].items()))
        return 0
    except sp.PlanError as exc:
        print(f"ci/extended_plan.py: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
