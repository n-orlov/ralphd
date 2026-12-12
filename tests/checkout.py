"""The checkout the package under test finds itself in.

A test module finds the files it reads for itself (`tests/stub-docker`, `docs/`) next to its own file.
The package finds its source checkout from its own file instead (`ralphd.cli.image.source_root`: the
directory that holds `src/ralphd`), and hashes, builds and installs from there. In the gate the two
are one repository. A mutation shard (ci/mutation.py, docs/testing.md "Mutation testing") runs the
same tests with `PYTHONPATH` at its mutants tree's `src`, so `ralphd` is imported from the tree, and
the checkout it finds is the tree: `complete_tree` copies the checkout data next to the tree's `src`,
and the image inputs hash the tree's own `src/ralphd`, mutated copies included.

So a test that compares what the package resolves with "this checkout" compares it with
`PRODUCT_CHECKOUT`, the directory that holds the imported `ralphd` package's `src/`, never with its own
file's repository.
"""

from __future__ import annotations

from pathlib import Path

import ralphd

PRODUCT_CHECKOUT = Path(ralphd.__file__).resolve().parent.parent.parent
