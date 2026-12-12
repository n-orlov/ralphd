"""A collect-only plugin: write every collected node's tier and layer markers to
the JSON file named by RALPHD_TIER_DUMP, and/or the node ids that carry the
`ambient` marker to the JSON file named by RALPHD_AMBIENT_DUMP, and/or every collected node's layer
markers to the JSON file named by RALPHD_LAYER_DUMP (both written at session finish, from the
markers as they stand after every collection hook has run). Loaded with
`-p tier_dump` by tests/tier_layers.py, so the shim guard, the layer ceilings and
the ambient marker guard and the layout guard read markers from a real collection instead of
re-deriving them."""

from __future__ import annotations

import json
import os

import pytest

_NAMES = {"smoke", "fast", "docker", "browser", "nightly", "unit", "component", "e2e", "gate"}
_LAYERS = {"unit", "component", "e2e"}


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    """The dumps read the items' markers once every collection hook has finished:
    `pytest_collection_modifyitems` and `pytest_collection_finish` (a conftest or a plugin may
    add a marker in either) have run by now, so the markers read here are the final ones, the
    ones the run would start with. Nothing is run: the session is collect-only."""
    items = getattr(session, "items", ())
    layer_out = os.environ.get("RALPHD_LAYER_DUMP")
    if layer_out:
        layers = {item.nodeid: sorted({m.name for m in item.iter_markers()} & _LAYERS)
                  for item in items}
        with open(layer_out, "w", encoding="utf-8") as fh:
            json.dump(layers, fh)
    ambient_out = os.environ.get("RALPHD_AMBIENT_DUMP")
    if not ambient_out:
        return
    carriers = [item.nodeid for item in items
                if any(m.name == "ambient" for m in item.iter_markers())]
    with open(ambient_out, "w", encoding="utf-8") as fh:
        json.dump(carriers, fh)


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    out = os.environ.get("RALPHD_TIER_DUMP")
    if not out:
        return
    data = {item.nodeid: sorted({m.name for m in item.iter_markers()} & _NAMES) for item in items}
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
