"""`test_dist_controller_queries.py` on a catalogue of schema 3 (B.3, B.6): the same frames, commands and
sends, and the same few reads that may go through a table."""

from __future__ import annotations

import functools
from collections.abc import Iterator
from pathlib import Path

import pytest

from ralphd.dist.store import catalogue as store
from ralphd.testing.distfake import needs

needs.require_websockets()

from tests.component.distributed import test_dist_controller_queries as queries

pytestmark = pytest.mark.component

# every test of that module, collected here too, with the `plane` below
globals().update({name: value for name, value in vars(queries).items() if name.startswith("test_")})


@pytest.fixture
def plane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[queries.Plane]:
    made = functools.partial(store.create_catalogue, migrations=store.JOURNALLED)
    monkeypatch.setattr(queries.store, "create_catalogue", made)
    plane = queries.Plane(tmp_path)
    assert store.schema_version(plane.conn) == 3
    yield plane
    plane.close()
