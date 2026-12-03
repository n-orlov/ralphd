"""A collect-only plugin: write every collected node's tier and layer markers to
the JSON file named by RALPHD_TIER_DUMP. Loaded with `-p tier_dump` by
tests/tier_layers.py, so the shim guard and the layer ceilings read membership
from a real collection instead of re-deriving it."""

from __future__ import annotations

import json
import os

import pytest

_NAMES = {"smoke", "fast", "docker", "browser", "unit", "component", "e2e", "gate"}


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    out = os.environ.get("RALPHD_TIER_DUMP")
    if not out:
        return
    data = {item.nodeid: sorted({m.name for m in item.iter_markers()} & _NAMES) for item in items}
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
