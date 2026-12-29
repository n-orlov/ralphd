"""The bound of a node name and of an installation identity (PRD A.3) [``node_names_are_bounded``].

The opening's frames hold both. Whatever takes either from outside asks `too_long`: a configuration,
``register``, the issue of an enrolment token and the ``node`` of a ``submit``.
"""

from __future__ import annotations

from ralphd.dist.protocol import seam

MAX_NAME_BYTES = 255  # as UTF-8
BOUND = f"at most {MAX_NAME_BYTES} bytes as UTF-8"


def too_long(name: str) -> bool:
    """Whether `name`, a node name or an installation identity, is to be refused."""
    return len(name.encode("utf-8", "surrogateescape")) > MAX_NAME_BYTES and seam.enabled("node_names_are_bounded")
