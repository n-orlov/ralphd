"""A collect-only plugin: write every collected node's lane and layer markers to
the JSON file named by RALPHD_TIER_DUMP, and/or the node ids that carry the
`ambient` marker to the JSON file named by RALPHD_AMBIENT_DUMP, and/or every collected node's layer
markers to the JSON file named by RALPHD_LAYER_DUMP (both written at session finish, from the
markers as they stand after every collection hook has run). Loaded with
`-p tier_dump` by tests/tier_layers.py, so the shard plan, the layer ceilings and
the ambient marker guard and the layout guard read markers from a real collection instead of
re-deriving them.

When RALPHD_COLLECT_MODULES names a file of module paths (one per line, relative to the
invocation directory), the session collects exactly those modules out of the directory it was
given: each of them and each directory on the way to one is collected whatever an ignore rule
says, as if it had been named on the command line, and every other path is ignored. That is how
tests/tier_layers.py's `_collect_dump` collects a module list without naming every module, which
makes pytest list a directory again for each module named in it."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

_WANTED: dict[str, tuple[frozenset[Path], frozenset[Path]]] = {}


def _wanted(config) -> tuple[frozenset[Path], frozenset[Path]] | None:
    """The modules RALPHD_COLLECT_MODULES lists, and every directory above one, as the absolute
    paths pytest hands `pytest_ignore_collect`; None when the variable is unset."""
    listing = os.environ.get("RALPHD_COLLECT_MODULES")
    if not listing:
        return None
    if listing not in _WANTED:
        base = Path(config.invocation_params.dir)
        with open(listing, encoding="utf-8") as fh:
            files = frozenset(base / line.strip() for line in fh if line.strip())
        dirs = frozenset(parent for path in files for parent in path.parents)
        _WANTED[listing] = (files, dirs)
    return _WANTED[listing]


@pytest.hookimpl(tryfirst=True)
def pytest_ignore_collect(collection_path, config):
    wanted = _wanted(config)
    if wanted is None:
        return None
    files, dirs = wanted
    path = Path(collection_path)
    return not (path in files or path in dirs)


_NAMES = {"docker", "browser", "nightly", "unit", "component", "e2e", "gate"}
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
