#!/usr/bin/env python3
"""Do the gate's shard stages run side by side? (PRD E.3, steer 002)

Reads the JSON of a Jenkins build's ``wfapi/describe`` (a ``stages`` list whose entries carry
``name``, ``startTimeMillis`` and ``durationMillis``), keeps the stages named like a shard of the
plan (``unit-01``, ``component-07``, ``e2e-gate-01``), and reports each one's start offset from the
first shard start and the most stages that were running at the same moment. A serial timeline, each
shard starting after the one before it ended, has a peak of 1 and fails the check.

    ci/stage_timeline.py describe.json [--min-concurrent 2] [--plan ci/shard-plan.json]

Exit status 0 when the peak reaches ``--min-concurrent``, 1 when it does not, 2 on unreadable input.
The module needs only the standard library, so the lane wrapper can run it in the pinned image.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path

SHARD_NAME = re.compile(r"^(?:unit|component|e2e-gate)-\d+$")


class TimelineError(ValueError):
    pass


def plan_shard_ids(plan: Mapping) -> set[str]:
    """Every shard id the plan holds."""
    return {shard["id"] for sel in plan["selections"].values() for shard in sel["shards"]}


def shard_stages(describe: Mapping, ids: Iterable[str] | None = None) -> list[dict]:
    """The shard stages of a wfapi describe, ordered by start: name, start, end (milliseconds)."""
    wanted = set(ids) if ids is not None else None
    out = []
    for stage in describe.get("stages") or []:
        name = stage.get("name", "")
        if not (name in wanted if wanted is not None else SHARD_NAME.match(name)):
            continue
        try:
            start = int(stage["startTimeMillis"])
            duration = int(stage["durationMillis"])
        except (KeyError, TypeError, ValueError) as exc:
            raise TimelineError(f"stage {name!r} has no usable startTimeMillis/durationMillis") from exc
        out.append({"name": name, "start": start, "end": start + duration,
                    "status": stage.get("status", "")})
    out.sort(key=lambda s: (s["start"], s["name"]))
    return out


def start_offsets(stages: list[dict]) -> dict[str, float]:
    """Seconds from the first shard start to each shard's own start."""
    if not stages:
        return {}
    first = min(s["start"] for s in stages)
    return {s["name"]: (s["start"] - first) / 1000.0 for s in stages}


def peak_concurrency(stages: list[dict]) -> int:
    """The most shard stages running at one instant. A stage that ends when another starts does
    not overlap it."""
    events = []
    for s in stages:
        if s["end"] > s["start"]:
            events.append((s["start"], 1))
            events.append((s["end"], -1))
        else:
            events.append((s["start"], 0))
    # at one instant, ends sort before starts
    events.sort(key=lambda e: (e[0], e[1]))
    running = peak = 0
    for _, delta in events:
        running += delta
        peak = max(peak, running)
    return max(peak, 1) if stages else 0


def check(describe: Mapping, *, min_concurrent: int, ids: Iterable[str] | None = None) -> list[str]:
    """The problems with a timeline: none when at least ``min_concurrent`` shard stages overlapped."""
    stages = shard_stages(describe, ids)
    if len(stages) < 2:
        return [f"{len(stages)} shard stage(s) in the timeline: nothing to compare"]
    peak = peak_concurrency(stages)
    if peak < min_concurrent:
        return [f"at most {peak} shard stage(s) ran at once across {len(stages)} stages, "
                f"{min_concurrent} wanted: the shards ran one after another"]
    return []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("describe", type=Path, help="wfapi/describe JSON of a build")
    parser.add_argument("--min-concurrent", type=int, default=2)
    parser.add_argument("--plan", type=Path, default=None,
                        help="take the shard ids from this plan instead of the name pattern")
    args = parser.parse_args(argv)
    try:
        describe = json.loads(args.describe.read_text())
        ids = plan_shard_ids(json.loads(args.plan.read_text())) if args.plan else None
        stages = shard_stages(describe, ids)
        problems = check(describe, min_concurrent=args.min_concurrent, ids=ids)
    except (OSError, ValueError, KeyError) as exc:
        print(f"stage_timeline: {exc}", file=sys.stderr)
        return 2
    offsets = start_offsets(stages)
    for s in stages:
        print(f"{s['name']:<16} start +{offsets[s['name']]:8.1f}s  ran {(s['end'] - s['start']) / 1000:8.1f}s  {s['status']}")
    print(f"shard stages: {len(stages)}  peak concurrent: {peak_concurrency(stages)}")
    for p in problems:
        print(f"PROBLEM: {p}")
    print("overlap: " + ("none" if problems else "yes"))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
