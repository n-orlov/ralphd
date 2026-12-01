"""``python -m ralphd.testing.l2 reap (--attempt A | --stale | --all-attempts)``: the cleanup a
SIGKILLed session needs. Placement comes from RALPHD_L2_PLACEMENT (default all-local)."""
from __future__ import annotations

import argparse
import json
import sys

from .placement import Placement
from .stack import reap, reap_stale


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ralphd.testing.l2")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("reap")
    g = r.add_mutually_exclusive_group(required=True)
    g.add_argument("--attempt")
    g.add_argument("--stale", action="store_true", help="what a dead session left")
    g.add_argument("--all-attempts", action="store_true")
    a = ap.parse_args(argv)
    placement = Placement.load()
    if a.stale:
        out = reap_stale(placement)
    else:
        out = reap(placement, a.attempt, all_attempts=a.all_attempts)
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
