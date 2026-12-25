"""Task 005 (v0.27 PRD D.1, cure round, #275): the read bound over the live writer's own index.

The `index_kind="live"` cases of the main test written in test_live_logs_prefix_read_bound.py, which
runs its `index_kind="rebuilt"` cases.
"""

from __future__ import annotations

from tests.component.hub import test_live_logs_prefix_read_bound as prefix_read_bound
from tests.param_cases import cases_of

test_live_logs_prefix_stays_within_the_bound_and_renders_exactly = cases_of(
    prefix_read_bound.test_live_logs_prefix_stays_within_the_bound_and_renders_exactly,
    index_kind="live")
