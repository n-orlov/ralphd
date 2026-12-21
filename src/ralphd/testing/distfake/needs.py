"""The clean skip for a module that needs `websockets` (PRD A.2).

`websockets` ships in the `dist` extra, not in the core install. A test module that drives the wire
starts with `require_websockets()`; when the library is missing (or hidden) the module skips with a
reason that names the extra, so nothing fails for want of an install.
"""

from __future__ import annotations

import importlib

SKIP_REASON = (
    "websockets is not installed: the distributed-run tests need the `dist` extra "
    "(pip install 'ralphd[dist]')"
)


def websockets_missing() -> bool:
    """True when `import websockets` fails."""
    try:
        importlib.import_module("websockets")
    except ImportError:
        return True
    return False


def require_websockets() -> None:
    """Skip the calling module, naming the `dist` extra, when `websockets` cannot be imported."""
    if websockets_missing():
        import pytest

        pytest.skip(SKIP_REASON, allow_module_level=True)
