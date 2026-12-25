"""``python -m ralphd.dist.launcher <config>``."""

from __future__ import annotations

import sys

from ralphd.dist.launcher.server import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
