"""``python -m ralphd.dist.controller [--init] <config>``, and the offline recovery of an admin token,
``python -m ralphd.dist.controller --new-admin-token <config> --token-file <new path>``."""

from __future__ import annotations

import sys
from collections.abc import Callable

from ralphd.dist import extra


def _load() -> Callable[[list[str]], int]:
    from ralphd.dist.controller.start import main

    return main


if __name__ == "__main__":
    sys.exit(extra.run("controller", _load, sys.argv[1:]))
