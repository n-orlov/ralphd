"""The one judgement of a presented credential, for both interfaces (PRD B.3).

An interface says what its request presented (`from_line` for the admin socket's ``token``,
`from_headers` for the API's ``Authorization``), and `judge` gives the principal or the refusal. Under
``auth: none`` the principal is `local` and a request that presents a credential is refused. Under
``auth: token`` the one credential is a bearer token. A refused credential never falls back to another
principal [``one_credential``].
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from ralphd.dist import admin
from ralphd.dist.controller import audit, authority, tokens
from ralphd.dist.controller.ledger import View
from ralphd.dist.protocol import seam

BEARER = "bearer"


@dataclass(frozen=True)
class Presented:
    """What a request presented: nothing, one token, or something that is not one bearer token."""

    token: str | None = field(default=None, repr=False)
    malformed: bool = False

    @property
    def given(self) -> bool:
        return self.malformed or self.token is not None


def from_line(token: str | None) -> Presented:
    """The socket line's member ``token``."""
    return Presented(token)


def from_headers(values: Sequence[str]) -> Presented:
    """The values of a request's ``Authorization`` headers: none, or one of the scheme ``Bearer``."""
    if not values:
        return Presented()
    scheme, _, token = values[0].partition(" ")
    if len(values) > 1 or scheme.lower() != BEARER or not token.strip():
        return Presented(malformed=True)
    return Presented(token.strip())


def judge(view: View, presented: Presented, *, auth: str, now: float) -> audit.Principal:
    """The principal of what was presented, or its refusal. ``invalid`` says nothing of a token: that it
    is ``wrong_controller``, ``revoked`` or ``expired`` is told only once its secret matched."""
    if auth == "none":
        if not presented.given:
            return audit.LOCAL
        return _refused("bad_credential_shape", presented)
    if presented.malformed:
        return _refused("bad_credential_shape", presented)
    if presented.token is None:
        raise admin.Refused("credential_required")
    found = tokens.match(view, presented.token)
    if found is None:
        return _refused("invalid", presented)
    if found.controller_id != view.catalogue_id:
        return _refused("wrong_controller", presented)
    reason = authority.standing(found.expires_at, found.revoked_at, now=now)
    return found.principal if reason is None else _refused(reason, presented)


def _refused(reason: str, presented: Presented) -> audit.Principal:
    """Refuse a presented credential. Disabled, the request falls back to `local`."""
    if seam.enabled("one_credential"):
        raise admin.Refused(reason)
    return audit.LOCAL
