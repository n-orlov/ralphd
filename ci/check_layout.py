#!/usr/bin/env python3
"""ci/check_layout.py [--collect] [<checkout>] -- run the layout guard over a checkout and exit 1
naming every problem. The guard is `tests.tier_layers.layout_problems` (docs/testing.md, "The
layout guard"): a test module outside tests/unit/, tests/component/<area>/ and tests/e2e/, a
tests/component/ module outside the nine areas, a layer marker that contradicts its
directory, and a selection or declaration of a retired tier. Without --collect it needs only the standard library and reads the source. With
--collect it only asks a real `pytest --collect-only` session of the layer directories which
items carry a layer marker other than their directory's (it needs pytest and whatever the test
tree's conftests import). The lint lane runs both (ci/jenkins-tier.sh lint)."""

from __future__ import annotations

import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    args = argv[1:]
    collect = "--collect" in args
    args = [a for a in args if a != "--collect"]
    root = Path(args[0]) if args else Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(root))
    from tests.tier_layers import collected_layer_contradictions, layout_problems

    name = "layout guard, collected markers" if collect else "layout guard"
    problems = collected_layer_contradictions(root) if collect else layout_problems(root)
    if problems:
        print(f"{name}: FAILED")
        for line in problems:
            print(f"  {line}")
        return 1
    print(f"{name}: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
