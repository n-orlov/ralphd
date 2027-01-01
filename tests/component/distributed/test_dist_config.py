"""A.3 and Decisions 5-8: the controller's configuration keys, and what is refused before anything opens.

A refused case runs ``python -m ralphd.dist.controller <config>`` as a child that logs every socket it
binds, database it connects and file it opens beside the catalogue (``test_dist_worker_listener``), and
``--init`` on the same file.
"""

from __future__ import annotations

import json
import math
import os
from typing import Any

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import config as configuration
from ralphd.dist.controller import start
from ralphd.dist.protocol import codec
from tests.component.distributed import journalled
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_tls import certificates  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_worker_listener import Command, command  # noqa: F401 - fixtures
from tests.event_wait import wait_scale

pytestmark = pytest.mark.component

AWAY = "10.0.0.1"  # an address off loopback
API = {"api_host": "127.0.0.1", "api_port": 0}
CERT = {"tls_cert_file": "/etc/dist/worker.crt", "tls_key_file": "/etc/dist/worker.key"}
API_CERT = {"api_tls_cert_file": "/etc/dist/api.crt", "api_tls_key_file": "/etc/dist/api.key"}
TOKEN = {"auth": "token"}
KEY = {"node_auth": "key"}

# every key with values of another type, or outside what the key takes
WRONG: dict[str, list[Any]] = {
    "listen_host": [1, None, ""],
    "listen_port": ["0", True, 65536, -1, 0.5],
    "catalogue": [1, None],
    "admin_socket": [["a"], "relative.sock"],
    "heartbeat_interval": ["5", 0, 1.5],
    "heartbeat_deadline": [None, -15, 2**53],
    "api_host": [1, None, ""],
    "api_port": ["0", 65536],
    "api_host_names": ["controller.example", [1], [""], ["controller.example:80"], ["[::1]"], ["a b"], None],
    "tls_cert_file": [1, "relative.crt", None],
    "tls_key_file": [False, "relative.key"],
    "api_tls_cert_file": [1, ""],
    "api_tls_key_file": [{}, "relative.key"],
    "plaintext_behind_tls_proxy": ["yes", 1],
    "api_plaintext_behind_tls_proxy": ["true", 0],
    "auth": ["key", "Token", True, None, [1.5], {"mode": -1}, "\ud800"],
    "node_auth": ["token", "", 0],
    "first_admin_file": [1, "relative", None],
    "call_limit": ["10", 0],
    "journal_dir": [1, "relative", None],
    "marks_dir": [False, "relative", None],
    "node_grace_seconds": [59, "60", True, None],
    "node_grace_seconds_per_node": [[], 5, None, {"node-a": 59}, {"node-a": "60"}, {"": 60}, {"n" * 256: 60}],
    "stop_timeout_seconds": [0, "30", None],
    "orphans": ["adopt", "keep", 1, None],
    **{name: ["1", 0, None] for name in configuration.LIMITS},
}


def test_the_table_has_a_wrong_value_for_every_key_there_is() -> None:
    assert set(WRONG) == set(configuration.CONFIG_FIELDS) | set(configuration.OPTIONAL)


def refused_by_both(command: Command, key: str) -> None:  # noqa: F811
    """The start and ``--init`` call the file a bad config, naming `key` first."""
    command.refused(f"controller: bad config: {key} ", start.EXIT_BAD_CONFIG)
    assert start.main(["--init", str(command.config)]) == start.EXIT_BAD_CONFIG


@pytest.mark.parametrize("key", list(WRONG))
def test_a_value_of_another_type_is_refused_naming_its_key(command, capsys, key) -> None:  # noqa: F811
    good = codec.decode(command.config.read_bytes()) | API
    for wrong in WRONG[key]:
        command.config.write_text(json.dumps(good | {key: wrong}))
        for form in ([], ["--init"]):
            assert start.main([*form, str(command.config)], serve=_never) == start.EXIT_BAD_CONFIG, wrong
            said = capsys.readouterr().err
            assert said.startswith("controller: bad config: ") and key in said, (wrong, said)
    # and one of them as the command runs, with nothing opened
    command.config.write_text(json.dumps(good | {key: WRONG[key][0]}))
    command.log.unlink(missing_ok=True)
    command.refused(f"controller: bad config: {key} ", start.EXIT_BAD_CONFIG)


async def _never(controller, config, ledger) -> None:
    raise AssertionError("a refused configuration was served")


@pytest.mark.parametrize(
    "change, key",
    [
        ({"colour": 1}, "colour"),
        ({"listen_host": "controller.example"}, "listen_host"),
        (API | {"api_host": "controller.example"}, "api_host"),
        (API | {"api_host": "localhost"}, "api_host"),
        ({"api_host": "127.0.0.1"}, "api_port"),
        ({"api_port": 0}, "api_host"),
        ({"tls_cert_file": "/etc/dist/worker.crt"}, "tls_key_file"),
        ({"tls_key_file": "/etc/dist/worker.key"}, "tls_cert_file"),
        (API | {"api_tls_cert_file": "/etc/dist/api.crt"}, "api_tls_key_file"),
        (API | {"api_tls_key_file": "/etc/dist/api.key"}, "api_tls_cert_file"),
        # `auth: none` with a listener off loopback
        (API | API_CERT | {"api_host": AWAY}, "auth"),
        (API | API_CERT | {"api_host": "0.0.0.0"}, "auth"),
        (API | {"api_host": AWAY, "api_plaintext_behind_tls_proxy": True}, "api_plaintext_behind_tls_proxy"),
        # the proxy option with `none` on the same listener
        (API | {"api_plaintext_behind_tls_proxy": True}, "api_plaintext_behind_tls_proxy"),
        # a missing certificate off loopback
        (API | TOKEN | {"api_host": AWAY}, "api_tls_cert_file"),
        (API | TOKEN | {"api_host": "::"}, "api_tls_cert_file"),
        # a link's pool of frames under twice its calls
        ({"link_credit_frames": 63}, "link_credit_frames"),
        ({"link_max_calls": 33}, "link_credit_frames"),
    ],
    ids=[
        "unknown_key",
        "worker_listener_name",
        "api_name",
        "api_localhost",
        "api_without_port",
        "api_without_host",
        "certificate_without_key",
        "key_without_certificate",
        "api_certificate_without_key",
        "api_key_without_certificate",
        "auth_none_api_private",
        "auth_none_api_wildcard",
        "auth_none_api_private_behind_a_proxy",
        "auth_none_behind_a_proxy",
        "api_private_without_certificate",
        "api_wildcard_without_certificate",
        "pool_under_twice_the_default_calls",
        "calls_over_half_the_default_pool",
    ],
)
def test_a_forbidden_configuration_is_refused_before_anything_opens(command, change, key) -> None:  # noqa: F811
    command.configure(**change)

    refused_by_both(command, key)


@pytest.mark.parametrize(
    "change, key",
    [
        (CERT | {"listen_host": AWAY}, "auth"),
        (CERT | TOKEN | {"listen_host": AWAY}, "node_auth"),
        (CERT | TOKEN | {"listen_host": "::"}, "node_auth"),
        ({"plaintext_behind_tls_proxy": True}, "plaintext_behind_tls_proxy"),
        (TOKEN | KEY | {"listen_host": AWAY}, "tls_cert_file"),
    ],
    ids=[
        "auth_none_worker_private",
        "node_auth_none_private",
        "node_auth_none_wildcard",
        "node_auth_none_behind_a_proxy",
        "worker_private_without_certificate",
    ],
)
def test_a_forbidden_worker_listener_is_refused_by_start_and_init(command, capsys, change, key) -> None:  # noqa: F811
    """Both name the key of the combination; an ordinary start gives A.1's reason for it."""
    command.configure(**change)

    command.refused(f"controller: worker_listener_needs_keys: {key} ", start.EXIT_REFUSED)
    assert start.main(["--init", str(command.config)]) == start.EXIT_BAD_CONFIG
    assert capsys.readouterr().err.startswith(f"controller: bad config: {key} ")


# --- the mode that needs a file of its own ---------------------------------------------------------------


@pytest.mark.parametrize(
    "key, value",
    [("auth", "token"), ("auth", None)],
    ids=["auth_token", "auth_left_out"],
)
def test_auth_token_needs_its_first_admin_file(command, capsys, key, value) -> None:  # noqa: F811
    """`value` None leaves the key out, as an a1 configuration does."""
    document = codec.decode(command.config.read_bytes())
    del document[key]
    command.config.write_bytes(codec.canonical_dumps(document | ({} if value is None else {key: value})))

    # the start has to read whether the first-admin mark is there, and then serves nothing
    served: list[object] = []

    async def serve(*args: object) -> None:
        served.append(args)

    assert start.main([str(command.config)], serve=serve) == start.EXIT_BAD_CONFIG
    assert served == []
    assert capsys.readouterr().err.startswith("controller: bad config: first_admin_file ")
    # `--init` takes the file: it gets as far as the stores already there, which hold nothing yet (A.3)
    assert start.main(["--init", str(command.config)]) == 0
    assert capsys.readouterr().err == ""


# --- what is accepted ------------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["key", None], ids=["key", "left_out"])
def test_node_auth_key_starts_on_loopback(command, mode) -> None:  # noqa: F811
    """`mode` None leaves the key out, which means ``key``."""
    document = codec.decode(command.config.read_bytes())
    del document["node_auth"]
    command.config.write_bytes(codec.canonical_dumps(document | ({} if mode is None else {"node_auth": mode})))

    command.accepted("127.0.0.1")


def test_a_configuration_without_an_api_address_has_no_api_listener(command) -> None:  # noqa: F811
    command.log.unlink(missing_ok=True)

    command.accepted("127.0.0.1")

    bound = [line for line in command.logged().splitlines() if line.startswith("bind ")]
    assert sorted(line.startswith("bind (") for line in bound) == [False, True], bound  # the socket and one TCP


def test_every_key_is_taken_and_the_request_timeout_reaches_the_controller(command, certificates) -> None:  # noqa: F811
    seen: list[tuple[float, dict]] = []
    limits: list[tuple[int, int, int]] = []

    async def serve(controller, config, ledger) -> None:
        seen.append((controller.request_timeout, config))
        limits.append((controller.link_max_calls, controller.link_credit_frames, controller.clients.limit))

    every = API | CERT | API_CERT | {name: 7 for name in configuration.LIMITS}
    every["link_credit_frames"] = 14  # the pool is at least twice the calls
    every |= {"plaintext_behind_tls_proxy": False, "api_plaintext_behind_tls_proxy": False}
    # not under the command's heartbeat_deadline, which is scaled for a slow agent
    every |= {"call_limit": 40 * max(1, math.ceil(wait_scale())), "first_admin_file": "/var/lib/dist/admin.token"}
    every |= {"api_host_names": ["controller.example", "::1", "10.0.0.1"]}
    # the start loads both listeners' files
    pair = str(certificates / "loopback.pem"), str(certificates / "loopback.key")
    every |= dict(zip(("tls_cert_file", "tls_key_file"), pair, strict=True))
    every |= dict(zip(("api_tls_cert_file", "api_tls_key_file"), pair, strict=True))
    command.configure(**every)

    assert start.main([str(command.config)], serve=serve) == 0

    ((timeout, config),) = seen
    assert timeout == 7
    assert limits == [(7, 14, 7)]
    assert {name: config[name] for name in every} == every
    assert set(config) == set(configuration.CONFIG_FIELDS) | set(configuration.OPTIONAL)


def test_what_a_configuration_leaves_out_takes_its_default(tmp_path) -> None:
    """A configuration that holds the required keys alone."""
    path = tmp_path / "controller.json"
    a1 = {
        "listen_host": "127.0.0.1",
        "listen_port": 0,
        "catalogue": str(tmp_path / "catalogue.db"), **journalled.directories(str(tmp_path / "catalogue.db")),
        "admin_socket": str(tmp_path / "admin.sock"),
        "heartbeat_interval": 1,
        "heartbeat_deadline": 5,
    }
    path.write_bytes(codec.canonical_dumps(a1))

    loaded = start.load_config(str(path))

    assert {name: value for name, value in loaded.items() if name not in a1} == {
        "api_host": None,
        "api_port": None,
        "api_host_names": (),
        "tls_cert_file": None,
        "tls_key_file": None,
        "api_tls_cert_file": None,
        "api_tls_key_file": None,
        "plaintext_behind_tls_proxy": False,
        "api_plaintext_behind_tls_proxy": False,
        "auth": "token",
        "node_auth": "key",
        "first_admin_file": None,
        "call_limit": 10,
        "max_body_bytes": 524288,
        "token_default_days": 90,
        "token_max_days": 365,
        "max_unwelcomed_connections": 64,
        "request_timeout": 30,
        "link_max_calls": 32,
        "link_credit_frames": 64,
        "max_clients": 256,
        "download_stall_timeout": 30,
        "viewer_stall_timeout": 5,
        "node_grace_seconds": 1800,
        "node_grace_seconds_per_node": {},
        "stop_timeout_seconds": 30,
        "orphans": "hold",
    }


def test_the_orphan_mode_of_a_later_wave_is_refused_naming_the_two(tmp_path) -> None:
    path = tmp_path / "controller.json"
    path.write_bytes(codec.canonical_dumps(_six(tmp_path) | {"orphans": "adopt"}))

    with pytest.raises(configuration.BadConfig, match="orphans .*hold or stop"):
        start.load_config(str(path))


@pytest.mark.parametrize("where", ["marks_dir is the catalogue's", "marks_dir is in the journal's"])
def test_a_marks_directory_that_a_copy_of_a_store_would_take_is_refused(tmp_path, where: str) -> None:
    config = _six(tmp_path)
    inside = str(tmp_path) if "catalogue" in where else os.path.join(config["journal_dir"], "marks")
    path = tmp_path / "controller.json"
    path.write_bytes(codec.canonical_dumps(config | {"marks_dir": inside}))

    with pytest.raises(configuration.BadConfig, match="marks_dir is outside"):
        start.load_config(str(path))


def _six(tmp_path) -> dict:
    """The keys every configuration holds."""
    catalogue = str(tmp_path / "catalogue.db")
    return {
        "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": catalogue,
        "admin_socket": str(tmp_path / "admin.sock"), "heartbeat_interval": 1, "heartbeat_deadline": 5,
        **journalled.directories(catalogue),
    }


@pytest.mark.parametrize("deadline, limit", [(5, 10), (15, 15), (60, 60)])
def test_the_call_limit_left_out_is_the_longer_of_ten_seconds_and_the_heartbeat_deadline(
    tmp_path, deadline, limit
) -> None:
    path = tmp_path / "controller.json"
    path.write_bytes(
        codec.canonical_dumps(
            {
                "listen_host": "127.0.0.1",
                "listen_port": 0,
                "catalogue": str(tmp_path / "catalogue.db"), **journalled.directories(str(tmp_path / "catalogue.db")),
                "admin_socket": str(tmp_path / "admin.sock"),
                "heartbeat_interval": 1,
                "heartbeat_deadline": deadline,
            }
        )
    )

    assert start.load_config(str(path))["call_limit"] == limit


@pytest.mark.parametrize("deadline", [5, 15, 60])
def test_a_call_limit_set_equal_to_the_heartbeat_deadline_starts_and_a_shorter_one_is_refused(
    tmp_path, deadline
) -> None:
    path = tmp_path / "controller.json"
    config = {
        "listen_host": "127.0.0.1",
        "listen_port": 0,
        "catalogue": str(tmp_path / "catalogue.db"), **journalled.directories(str(tmp_path / "catalogue.db")),
        "admin_socket": str(tmp_path / "admin.sock"),
        "heartbeat_interval": 1,
        "heartbeat_deadline": deadline,
    }
    path.write_bytes(codec.canonical_dumps(config | {"call_limit": deadline}))
    assert start.load_config(str(path))["call_limit"] == deadline

    path.write_bytes(codec.canonical_dumps(config | {"call_limit": deadline - 1}))
    with pytest.raises(configuration.BadConfig) as refused:
        start.load_config(str(path))

    assert str(refused.value) == f"call_limit {deadline - 1} is shorter than heartbeat_deadline {deadline}"


@pytest.mark.parametrize(
    "change",
    [
        API | {"api_host": "::1"},
        API | TOKEN | API_CERT | {"api_host": AWAY},
        API | TOKEN | {"api_host": AWAY, "api_plaintext_behind_tls_proxy": True},
        API | TOKEN | {"api_plaintext_behind_tls_proxy": True},
        TOKEN | KEY | CERT | {"listen_host": AWAY},
        TOKEN | KEY | {"listen_host": AWAY, "plaintext_behind_tls_proxy": True},
    ],
    ids=[
        "api_on_v6_loopback",
        "api_off_loopback_with_tls",
        "api_off_loopback_behind_a_proxy",
        "api_on_loopback_behind_a_proxy",
        "worker_off_loopback_with_tls",
        "worker_off_loopback_behind_a_proxy",
    ],
)
def test_the_decisions_allow_these(tmp_path, change) -> None:
    """The combinations alone, with TLS files that are not there; the worker listener's real start is
    ``test_dist_worker_listener``'s."""
    path = tmp_path / "controller.json"
    base = {
        "listen_host": "127.0.0.1",
        "listen_port": 0,
        "catalogue": str(tmp_path / "catalogue.db"), **journalled.directories(str(tmp_path / "catalogue.db")),
        "admin_socket": str(tmp_path / "admin.sock"),
        "heartbeat_interval": 1,
        "heartbeat_deadline": 5,
        "auth": "none",
        "node_auth": "none",
    }
    path.write_bytes(codec.canonical_dumps(base | change))

    configuration.check_combinations(start.load_config(str(path)))
