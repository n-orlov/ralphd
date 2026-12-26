"""What counts as loopback (PRD Decisions 5 and 8), from an address literal alone: a name is never
looked up, and only `localhost` is taken by its name, where the address connected to is checked too.
Standard library only, so every end of the protocol may ask it.
"""

from __future__ import annotations

import ipaddress

# the one name a plaintext connection may be dialled by
NAME = "localhost"
_V4 = ipaddress.ip_network("127.0.0.0/8")
_V6 = ipaddress.ip_address("::1")


def is_loopback(literal: str) -> bool:
    """Inside ``127.0.0.0/8`` or ``::1``; `ValueError` for what is no address literal."""
    address = ipaddress.ip_address(literal)
    return address in _V4 if address.version == 4 else address == _V6


def is_loopback_literal(host: str) -> bool:
    """A loopback address literal. A name, whatever it resolves to, is none."""
    try:
        return is_loopback(host)
    except ValueError:
        return False
