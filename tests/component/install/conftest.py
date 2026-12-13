"""Run order of the install area's component tests.

The walker contract test (WALKER_CONTRACT) runs first in any session that
selects it. Every image-hash test reaches the one directory walker,
`ralphd.cli.image._collect`, and most of them hash a whole checkout from the
checkout's own working directory. A walker that scans the working directory
instead of the path it is given, a mutant of `_collect` under the mutation job,
rescans that checkout without end in those tests, and the run allocates until
the node stalls. The contract test hashes an explicitly rooted context from a
fresh, empty working directory, so under such a walker it fails by assertion
after one scan, and `-x` stops the run before any checkout-dependent test
starts. No test is dropped: the order changes, not the selection.
"""

from __future__ import annotations

import pytest

WALKER_CONTRACT = "tests/component/install/test_image_hash.py::test_hash_tree_can_hash_an_arbitrary_context"


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(items):
    first = [item for item in items if item.nodeid == WALKER_CONTRACT]
    items[:] = first + [item for item in items if item.nodeid != WALKER_CONTRACT]
