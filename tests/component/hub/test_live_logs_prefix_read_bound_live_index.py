"""Task 005 (v0.27 PRD D.1, cure round, #275): the read bound over the live writer's own index.

The `index_kind="live"` cases of the main test in test_live_logs_prefix_read_bound.py, whose
`index_kind="rebuilt"` cases stay there: same name, same body. That module describes the cases and
holds the fixtures and the assertion imported here.
"""

from __future__ import annotations

import pytest

from tests.component.hub.test_live_logs_prefix_read_bound import (
    _COLLAPSE_KINDS,
    _FIXTURES,
    _PREFIX_NAMES,
    _assert_bounded_and_exact,
)
from tests.covers import covers


@covers("SPEC §11.4")
@pytest.mark.parametrize("collapse", _COLLAPSE_KINDS)
@pytest.mark.parametrize("surface", ["live", "disk"])
@pytest.mark.parametrize("index_kind", ["live"])
@pytest.mark.parametrize("prefix_name", _PREFIX_NAMES)
@pytest.mark.parametrize("prelude_count,gap_count", _FIXTURES)
def test_live_logs_prefix_stays_within_the_bound_and_renders_exactly(
        tmp_path, monkeypatch, prelude_count, gap_count, prefix_name, index_kind,
        surface, collapse):
    """Every named prefix of every named fixture, on both `/logs` surfaces,
    first and a repeated request, for both the live writer's own published
    index and a fresh rebuild over the identical bytes, with and without
    the finished iteration's now-stale `collapse_index.json` left on disk:
    at most 1,000,000 bytes read per call (index and side-state bytes
    included), and the rendered lines equal the full renderer's own last
    `N` lines of that SAME truncated prefix exactly."""
    _assert_bounded_and_exact(tmp_path, monkeypatch, prelude_count, gap_count,
                              prefix_name, index_kind, surface, collapse)
