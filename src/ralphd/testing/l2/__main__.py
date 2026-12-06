"""``python -m ralphd.testing.l2 reap (--attempt A | --stale | --all-attempts)``: the cleanup a
SIGKILLed session needs. Placement comes from RALPHD_L2_PLACEMENT (default all-local).

``python -m ralphd.testing.l2 images --repo DIR``: what the CI Prepare stage runs. It plans every
L2 role (the stack's and the six install variants), the CI lane images and the job base
(container/Dockerfile's heavy head, which the docker tier's modules build on) from DIR, makes each
present on the placement's endpoints through ``ImageSet`` (built once, tagged by content hash,
pushed only when RALPHD_L2_REGISTRY or the placement names a registry), and prints one
``<role>=<ref>`` line per image. Nothing else builds an image in CI. ``--role R`` (repeatable)
limits it to the named roles and lane images: the arm64 worker builds only what its test runs.
``--platform P`` (repeatable, else RALPHD_L2_PLATFORMS) is a platform the registry must serve
every image for, besides the endpoint's own: Prepare publishes for the shards of every
architecture, so a cold agent of either pulls and never builds. It needs a registry."""
from __future__ import annotations

import argparse
import json
import sys

from .images import (JOB_BASE_ROLE, LANE_DIRS, ROLES, ImageSet, endpoint_platform, is_heavy,
                     publish_platforms)
from .placement import Placement
from .stack import reap, reap_stale


def ensure_images(placement: Placement, repo: str, *, work_dir: str | None = None,
                  docker=None, roles: list[str] | None = None,
                  platforms: frozenset[str] | None = None, mode: str = "ensure",
                  half: str | None = None, pinned: dict | None = None, heavy_only: bool = False):
    """Plan and ensure every L2 role, lane image and the job base of ``repo`` (only those named
    in ``roles``, when given: at least one L2 role, each an L2 role, a lane image or the job
    base); returns role -> ref."""
    if roles:
        unknown = sorted(set(roles) - set(ROLES) - set(LANE_DIRS) - {JOB_BASE_ROLE})
        if unknown:
            raise SystemExit(f"ralphd.testing.l2 images: unknown role(s) {unknown}; "
                             f"known: {sorted(ROLES) + sorted(LANE_DIRS) + [JOB_BASE_ROLE]}")
        if not set(roles) & set(ROLES):
            raise SystemExit("ralphd.testing.l2 images: --role names no L2 role")
    l2_roles = [r for r in ROLES if (not roles or r in roles) and (not heavy_only or is_heavy(r))]
    images = ImageSet.plan(placement, roles=l2_roles, work_dir=work_dir, docker=docker,
                           platforms=platforms, pinned=pinned)
    for role in LANE_DIRS:
        if not roles or role in roles:
            images.plan_lane(role, repo)
    if not roles or JOB_BASE_ROLE in roles:
        images.plan_job_base(repo)
    if mode == "plan":
        return images.plan_record()
    if mode == "check":
        # the heavy roles the registry does not serve yet: what the images job has to build
        ep = placement.endpoint_name("controller")
        d = images._docker(placement.endpoint_of("controller"), ep)
        return {"missing": images.missing(d, platforms or frozenset()), "platform": endpoint_platform(d),
                "refs": images.refs()}
    for ep in placement.used_endpoints():
        d = images._docker(placement.endpoints[ep], ep)
        for role in images.planned:
            if mode in ("half", "merge") and not is_heavy(role):
                continue
            if mode == "half":
                images.ensure_half(d, role, half)
            elif mode == "merge":
                images.merge_role(d, role)
            else:
                images.ensure_role(d, role)
    return images.refs()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ralphd.testing.l2")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("reap")
    g = r.add_mutually_exclusive_group(required=True)
    g.add_argument("--attempt")
    g.add_argument("--stale", action="store_true", help="what a dead session left")
    g.add_argument("--all-attempts", action="store_true")
    i = sub.add_parser("images")
    i.add_argument("--repo", default=".")
    i.add_argument("--work-dir")
    i.add_argument("--role", action="append", dest="roles",
                   help="build only this L2 role or lane image (repeatable); default: all of them")
    i.add_argument("--platform", action="append", dest="platforms",
                   help="a platform the registry must serve each image for, besides the "
                        "endpoint's (repeatable); default: RALPHD_L2_PLATFORMS")
    i.add_argument("--plan", action="store_true",
                   help="print each role's pinned base and tag as JSON; build nothing")
    i.add_argument("--half", metavar="PLATFORM",
                   help="build only this platform natively and push its half (<tag>-<arch>)")
    i.add_argument("--merge", action="store_true",
                   help="make each tag serve the publish platforms out of the pushed halves")
    i.add_argument("--heavy", action="store_true",
                   help="only the heavy images the images job publishes (the bases, git, the lane "
                        "images): no wheel is built, no source is read")
    i.add_argument("--check", action="store_true",
                   help="print the endpoint's platform and a missing=<role> line for each heavy role the registry does not serve yet")
    i.add_argument("--pinned", metavar="FILE",
                   help="the JSON --plan printed: plan these bases and refuse any other tag")
    a = ap.parse_args(argv)
    placement = Placement.load()
    if a.cmd == "images":
        platforms = publish_platforms(",".join(a.platforms)) if a.platforms else None
        pinned = json.loads(open(a.pinned).read()) if a.pinned else None
        mode = ("plan" if a.plan else "check" if a.check else "merge" if a.merge
                else "half" if a.half else "ensure")
        if mode == "check":
            out = ensure_images(placement, a.repo, work_dir=a.work_dir, roles=a.roles,
                                platforms=platforms, mode=mode, heavy_only=a.heavy, pinned=pinned)
            print(f"platform={out['platform']}")
            for role in out["missing"]:
                print(f"missing={role}")
            return 0
        if mode == "plan":
            print(json.dumps(ensure_images(placement, a.repo, work_dir=a.work_dir, roles=a.roles,
                                           platforms=platforms, mode=mode, heavy_only=a.heavy,
                                           pinned=pinned), sort_keys=True))
            return 0
        half = publish_platforms(a.half) if a.half else None
        for role, ref in sorted(ensure_images(placement, a.repo, work_dir=a.work_dir,
                                              roles=a.roles, platforms=platforms, mode=mode,
                                              half=next(iter(half)) if half else None,
                                              pinned=pinned, heavy_only=a.heavy).items()):
            print(f"{role}={ref}")
        return 0
    if a.stale:
        out = reap_stale(placement)
    else:
        out = reap(placement, a.attempt, all_attempts=a.all_attempts)
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
