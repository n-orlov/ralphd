"""``python -m ralphd.dist.worker [--init] <config>``."""

from __future__ import annotations

import sys

from ralphd.dist.worker.start import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
