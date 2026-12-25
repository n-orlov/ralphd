"""``python -m ralphd.dist.controller [--init] <config>``."""

from __future__ import annotations

import sys

from ralphd.dist.controller.start import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
