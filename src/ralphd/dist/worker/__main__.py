"""``python -m ralphd.dist.worker [--init | identity | join [--rotate]] <config>``."""

from __future__ import annotations

import sys
from collections.abc import Callable

from ralphd.dist import extra


def _load() -> Callable[[list[str]], int]:
    from ralphd.dist.worker.start import main

    return main


if __name__ == "__main__":
    sys.exit(extra.run("worker", _load, sys.argv[1:]))
