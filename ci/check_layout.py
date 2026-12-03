#!/usr/bin/env python3
"""ci/check_layout.py [<checkout>] -- run the layout guard over a checkout and exit 1 naming
every problem. The guard is `tests.tier_layers.layout_problems` (docs/testing.md, "The layout
guard"): a test module outside tests/unit/, tests/component/<area>/ and tests/e2e/, a
tests/component/ module outside the nine areas, and a layer marker that contradicts its
directory. It needs only the standard library, so the lint lane runs it in the same venv that
holds only ruff (ci/jenkins-tier.sh lint), with no project install and no index."""

from __future__ import annotations

import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    root = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(root))
    from tests.tier_layers import layout_problems

    problems = layout_problems(root)
    if problems:
        print("layout guard: FAILED")
        for line in problems:
            print(f"  {line}")
        return 1
    print("layout guard: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
