"""The witnesses of the client's guards, on its own command line against listeners that keep what each
connection sends (``test_dist_client_contexts``)."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.client import failure
from ralphd.testing.distfake import nominated
from tests.component.distributed.test_dist_client_contexts import TOKEN, client, listening  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_guards_dial import NAME, connected_away, resolve_to_loopback

pytestmark = pytest.mark.component


@pytest.mark.parametrize("variant", ["another_url_than_the_context_s"])
def test_guard_token_stays_with_context(client, variant: str) -> None:  # noqa: F811
    """A context's token is not sent to another URL that ``--controller`` or ``RALPHD_CONTROLLER`` gives."""
    with listening() as own, listening() as another:
        client.context("one", own.url, token_file=client.token_file())
        assert client("whoami") == failure.DONE and own.credentials() == [f"Bearer {TOKEN}"]

        for argv, env in (
            (["--controller", another.url, "whoami"], {}),
            (["whoami"], {"RALPHD_CONTROLLER": another.url}),
        ):
            with nominated.transition():
                status = client(*argv, **env)
            assert status == failure.DONE, client.said

        assert [path for path, _ in another.requests] == ["/api/v1/whoami"] * 2
        assert TOKEN.encode() not in another.received, (
            "leak: a context's token was sent to a URL that is not the context's"
        )


@pytest.mark.parametrize("variant", ["a_client_s_request"])
def test_guard_no_plaintext_off_loopback(client, monkeypatch, variant: str) -> None:  # noqa: F811
    """Refusal: a client's plain `http://` request that leads anywhere but to loopback."""
    with listening() as controller:
        resolve_to_loopback(monkeypatch, NAME, "localhost")
        connected_away(monkeypatch, controller.port)
        client.context("one", f"http://127.0.0.1:{controller.port}", token_file=client.token_file())
        statuses = []
        for host in ("0.0.0.0", NAME, "localhost"):
            with nominated.transition():
                statuses.append(client("--controller", f"http://{host}:{controller.port}", "whoami"))

        assert (controller.received, statuses) == (b"", [failure.REFUSED] * 3), (
            "refusal: a client's plain http:// request off loopback sent bytes or was not refused "
            "plaintext_off_loopback"
        )
