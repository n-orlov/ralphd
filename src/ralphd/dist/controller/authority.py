"""Authority holds at the commit (PRD B.4): a token's expiry and revocation, judged by the catalogue a
transition or a read's snapshot has.

`standing` is the one judgement of a token's age and revocation; the credential's first judgement
(``ralphd.dist.controller.credentials``) and every later one ask it. `still_holds` asks it again for a
principal that a token made: in the transition that commits a write or answers its replay
(``ralphd.dist.controller.writes``), and in the snapshot of a read [``authority_at_commit``]. A write
therefore falls wholly before or wholly after a revocation. What a command had bound before it is still
delivered: nothing asks again for a binding that is only sent.
"""

from __future__ import annotations

from ralphd.dist import admin
from ralphd.dist.controller import audit
from ralphd.dist.controller.ledger import View
from ralphd.dist.protocol import seam


def standing(expires_at: int, revoked_at: int | None, *, now: float) -> str | None:
    """Why a token is no good at `now`, ``None`` when it still is."""
    if revoked_at is not None:
        return "revoked"
    return "expired" if now >= expires_at else None


def still_holds(view: View, principal: audit.Principal | None, *, now: float) -> None:
    """Refuse a principal whose token was revoked or has expired by `now`. A principal that no token
    made (`local`) has nothing to lose."""
    if principal is None or not principal.by_token:
        return
    row = view.one("SELECT expires_at, revoked_at FROM api_tokens WHERE token_id = ?", (principal.id,))
    reason = "invalid" if row is None else standing(row[0], row[1], now=now)
    if reason is not None and seam.enabled("authority_at_commit"):
        raise admin.Refused(reason)
