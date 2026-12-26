"""The ``dist`` extra (PRD A.2): a process that needs one of its modules and lacks it exits naming the
extra."""

from __future__ import annotations

import sys
from collections.abc import Callable

# the third-party modules that the `dist` extra brings
MODULES: tuple[str, ...] = ("websockets", "cryptography")

EXIT_REFUSED = 1


def run(process: str, load: Callable[[], Callable[[list[str]], int]], argv: list[str]) -> int:
    """Import `process`'s entry point with `load` and run it, unless a module of the extra is missing."""
    try:
        main = load()
    except ImportError as exc:
        missing = (exc.name or "").partition(".")[0]
        if missing not in MODULES:
            raise
        print(
            f"{process}: the module {missing} is missing: install the dist extra (pip install 'ralphd[dist]')",
            file=sys.stderr,
        )
        return EXIT_REFUSED
    return main(argv)
