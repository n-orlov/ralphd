"""The witness of ``offloopback_needs_node_key``: the real start, with only the serving replaced."""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.dist.protocol import codec
from ralphd.testing.distfake import nominated
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixtures
from tests.component.distributed import journalled

pytestmark = pytest.mark.component


@pytest.mark.parametrize("variant", ["wildcard_and_proxy"])
def test_guard_offloopback_needs_node_key(short, capsys, variant: str) -> None:  # noqa: F811
    """Refusal: a worker listener on every address, and one on loopback behind a declared proxy."""
    served: list[str] = []

    async def serve(controller, config, ledger) -> None:
        served.append(config["listen_host"])  # in place of the listener and the admin socket

    def configured(**change) -> str:
        config = {
            "listen_host": "127.0.0.1",
            "listen_port": 0,
            "catalogue": str(short / "catalogue.db"), **journalled.directories(str(short / "catalogue.db")),
            "admin_socket": str(short / "admin.sock"),
            "heartbeat_interval": 5,
            "heartbeat_deadline": 15,
            "auth": "none",
            "node_auth": "none",
        }
        path = short / "controller.json"
        path.write_bytes(codec.canonical_dumps(config | change))
        return str(path)

    assert start.main(["--init", configured()]) == 0
    capsys.readouterr()

    answers = []
    with nominated.transition():
        for change in ({"listen_host": "0.0.0.0"}, {"plaintext_behind_tls_proxy": True}):
            status = start.main([configured(**change)], serve=serve)
            answers.append((status, capsys.readouterr().err.split(": ")[:2]))

    refused = (start.EXIT_REFUSED, ["controller", "worker_listener_needs_keys"])
    assert (answers, served) == ([refused, refused], []), (
        "refusal: a worker listener another machine could reach was not refused worker_listener_needs_keys"
    )
