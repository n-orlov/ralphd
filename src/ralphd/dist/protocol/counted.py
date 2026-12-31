"""Which writes of the controller's catalogue are counted changes (P.2.1): every one but these."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class Exceptions:
    """What a change may write without being counted by it."""

    tables: frozenset[str]
    columns: Mapping[str, frozenset[str]]  # of a table that is counted
    writer: str  # the module whose audit rows aren't counted; their form is that of other refusals'


# a1's history tables, the connection attempts, what a contact and a manifest note of a node, and the
# rows of the counted-refusal writer
EXCEPTIONS = Exceptions(
    tables=frozenset({"events", "event_cursors", "advertised_seqs", "node_disconnects", "connection_attempts"}),
    columns={"nodes": frozenset({"contact_at", "manifest_bytes", "manifest_limit", "manifest_refused"})},
    writer="ralphd.dist.controller.refusals",
)
