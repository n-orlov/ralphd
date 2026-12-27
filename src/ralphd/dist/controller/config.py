"""The controller's configuration (PRD A.3, Decisions 5-8): its keys, their types and defaults, and the
combinations of them that are refused.

The configuration is one JSON object. `load_config` refuses an unknown key, a missing one, a value of
another type and half of a pair; `check_combinations`, a combination the Decisions forbid. Both name
the key and open nothing but the configuration file.

The listeners are the worker's (``listen_host``, ``listen_port``) and the API's (``api_host``,
``api_port``, both left out when there is none). A listener's address is an IP literal, and loopback
(``127.0.0.0/8``, ``::1``) is decided from the literal alone. ``api_host_names`` are the further names
and addresses a client of the API may name it by in its ``Host``.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
from dataclasses import dataclass
from typing import Any

from ralphd.dist.protocol import codec, seam
from ralphd.dist.protocol.loopback import is_loopback

# the keys every configuration holds
CONFIG_FIELDS: dict[str, codec.Field] = {
    "listen_host": codec.STR,
    "listen_port": codec.UINT,
    "catalogue": codec.STR,
    "admin_socket": codec.STR,
    "heartbeat_interval": codec.POS,
    "heartbeat_deadline": codec.POS,
}

PROXY_KEY = "plaintext_behind_tls_proxy"  # the worker listener's
AUTH_MODES: tuple[str, ...] = ("token", "none")
NODE_AUTH_MODES: tuple[str, ...] = ("key", "none")


def _bool(value: Any) -> bool:
    if not isinstance(value, bool):
        raise codec.CodecError("not_boolean", type(value).__name__)
    return value


def _one_of(words: tuple[str, ...]) -> codec.Field:
    def check(value: Any) -> str:
        if not isinstance(value, str) or value not in words:
            raise codec.CodecError("not_allowed", " or ".join(words))
        return value

    return codec.Field("word", check)


def _path(value: Any) -> str:
    if not isinstance(value, str) or "\0" in value or not os.path.isabs(value):
        raise codec.CodecError("not_path", "an absolute path")
    return value


# a host name or an address literal, without a port
_HOST_NAME = re.compile(r"[A-Za-z0-9._-]+\Z")


def _is_host(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return _HOST_NAME.match(value) is not None
    return True


def _hosts(value: Any) -> list[str]:
    if not isinstance(value, list) or not all(_is_host(one) for one in value):
        raise codec.CodecError("not_hosts", "a list of host names and address literals, none with a port")
    return value


BOOL = codec.Field("bool", _bool)
HOSTS = codec.Field("hosts", _hosts)
PATH = codec.Field("path", _path)

# the limits, each a number of at least 1; a key left out takes the number here
LIMITS: dict[str, int] = {
    "max_body_bytes": 512 * 1024,  # the body of an API request
    "token_default_days": 90,  # the life of an API token created without one
    "token_max_days": 365,  # the longest life an API token may be given
    "max_unwelcomed_connections": 64,  # worker connections without a `welcome`
    "request_timeout": 30,  # seconds a `command` or `abort` waits for its answer
    "link_max_calls": 32,  # the run service's calls and streams on one link
    "link_credit_frames": 64,  # its pool of data frames on one link
    "max_clients": 256,  # its clients on one controller
    "download_stall_timeout": 30,  # seconds a download's client may take nothing
    "viewer_stall_timeout": 5,  # seconds a stream's client may take nothing while output waits
}
CALL_LIMIT = "call_limit"  # seconds; left out, the longer of CALL_LIMIT_FLOOR and heartbeat_deadline
CALL_LIMIT_FLOOR = 10
# the most a token's life may be configured to, so that every expiry is a date
TOKEN_DAYS_BOUND = 36500


@dataclass(frozen=True)
class Optional:
    field: codec.Field
    default: Any = None


OPTIONAL: dict[str, Optional] = {
    "api_host": Optional(codec.STR),
    "api_port": Optional(codec.UINT),
    "api_host_names": Optional(HOSTS, ()),
    "tls_cert_file": Optional(PATH),
    "tls_key_file": Optional(PATH),
    "api_tls_cert_file": Optional(PATH),
    "api_tls_key_file": Optional(PATH),
    PROXY_KEY: Optional(BOOL, False),
    "api_plaintext_behind_tls_proxy": Optional(BOOL, False),
    "auth": Optional(_one_of(AUTH_MODES), "token"),
    "node_auth": Optional(_one_of(NODE_AUTH_MODES), "key"),
    "first_admin_file": Optional(PATH),
    CALL_LIMIT: Optional(codec.POS),
    **{name: Optional(codec.POS, default) for name, default in LIMITS.items()},
}


class BadConfig(Exception):
    """The configuration cannot be used."""


def disk_budget(call_limit: float, key: str = CALL_LIMIT) -> int:
    """Half the call limit in whole milliseconds, rounded down: the disk budget `open` carries (E.2).
    Refused, naming `key`, which the limit comes from, when no frame can carry it."""
    half = int(call_limit * 500)
    if not 0 < half < codec.INT_LIMIT:
        raise BadConfig(
            f"{key} {call_limit} gives a disk budget of {half} ms, half the call limit: "
            f"it is from 1 to {codec.INT_LIMIT - 1}"
        )
    return half


def _key_of_a_refused_value(data: bytes) -> str:
    """``"<key>: "`` of the first member whose value the codec refuses at any depth, else ``""``.

    The codec refuses such a value (a float, a negative number, a lone surrogate) while it reads, before
    there is a key to name.
    """
    try:
        document = json.loads(data)
    except (ValueError, RecursionError):
        return ""
    for name, value in document.items() if isinstance(document, dict) else ():
        try:
            codec.decode(json.dumps({name: value}))
        except (codec.CodecError, RecursionError):
            return f"{name}: "
    return ""


def _typed(document: dict[str, Any]) -> dict[str, Any]:
    fields = {**CONFIG_FIELDS, **{name: one.field for name, one in OPTIONAL.items()}}
    for name in document:
        if name not in fields:
            raise BadConfig(f"{name} is not a key of the configuration")
    for name in CONFIG_FIELDS:
        if name not in document:
            raise BadConfig(f"{name} is missing")
    config = {name: one.default for name, one in OPTIONAL.items()}
    for name, value in document.items():
        try:
            config[name] = fields[name].check(value)
        except codec.CodecError as exc:
            raise BadConfig(f"{name} has a wrong value: {exc}") from None
    limit_from = CALL_LIMIT
    if config[CALL_LIMIT] is None:
        limit_from = "heartbeat_deadline"
        config[CALL_LIMIT] = max(CALL_LIMIT_FLOOR, config["heartbeat_deadline"])
    disk_budget(config[CALL_LIMIT], limit_from)
    if config["token_max_days"] > TOKEN_DAYS_BOUND:
        raise BadConfig(f"token_max_days is at most {TOKEN_DAYS_BOUND}")
    # a default left out is never longer than the longest life
    if "token_default_days" not in document:
        config["token_default_days"] = min(config["token_default_days"], config["token_max_days"])
    elif config["token_default_days"] > config["token_max_days"]:
        raise BadConfig("token_default_days is at most token_max_days")
    return config


def load_config(path: str) -> dict[str, Any]:
    """The configuration at `path`, typed, with every key of `CONFIG_FIELDS` and `OPTIONAL`."""
    data = b""
    try:
        with open(path, "rb") as handle:
            data = handle.read()
        document = codec.decode(data)
    except OSError as exc:
        raise BadConfig(str(exc)) from None
    except codec.CodecError as exc:
        raise BadConfig(f"{_key_of_a_refused_value(data)}{exc}") from None
    if not isinstance(document, dict):
        raise BadConfig("the configuration is one JSON object")
    config = _typed(document)
    for name in ("listen_host", "catalogue", "admin_socket"):
        if not config[name] or "\0" in config[name]:
            raise BadConfig(f"{name} is a non-empty string")
    for host, other in (("api_host", "api_port"), ("api_port", "api_host")):
        if config[host] is not None and config[other] is None:
            raise BadConfig(f"{other} is missing: {host} is set")
    for name in ("listen_host", "api_host"):
        if config[name] is None:
            continue
        try:
            ipaddress.ip_address(config[name])
        except ValueError:
            raise BadConfig(f"{name} is an IP literal, not a name") from None
    for name in ("listen_port", "api_port"):
        if config[name] is not None and config[name] > 65535:
            raise BadConfig(f"{name} is at most 65535")
    for listener in (_WORKER, _API):
        for have, lack in ((listener.cert, listener.key), (listener.key, listener.cert)):
            if config[have] is not None and config[lack] is None:
                raise BadConfig(f"{lack} is missing: {have} is set")
    if not os.path.isabs(config["admin_socket"]):
        raise BadConfig("admin_socket is an absolute path")
    if config["heartbeat_deadline"] <= config["heartbeat_interval"]:
        raise BadConfig("heartbeat_deadline is longer than heartbeat_interval")
    if config[CALL_LIMIT] < config["heartbeat_deadline"] and seam.enabled("call_limit_covers_heartbeat"):
        raise BadConfig(
            f"{CALL_LIMIT} {config[CALL_LIMIT]} is shorter than heartbeat_deadline {config['heartbeat_deadline']}"
        )
    if config["link_credit_frames"] < 2 * config["link_max_calls"]:
        raise BadConfig("link_credit_frames is at least twice link_max_calls")
    return config


@dataclass(frozen=True)
class _Listener:
    """The keys of one listener, and the authentication mode that guards it."""

    host: str
    mode: str
    cert: str
    key: str
    proxy: str


_WORKER = _Listener("listen_host", "node_auth", "tls_cert_file", "tls_key_file", PROXY_KEY)
_API = _Listener(
    "api_host", "auth", "api_tls_cert_file", "api_tls_key_file", "api_plaintext_behind_tls_proxy"
)


def _check_listener(config: dict[str, Any], listener: _Listener) -> None:
    host = config[listener.host]
    if host is None:
        return
    proxy = config[listener.proxy]
    if proxy and config[listener.mode] == "none":
        raise BadConfig(
            f"{listener.proxy} cannot be combined with {listener.mode} none: "
            "a proxy would make a loopback listener public"
        )
    if is_loopback(host):
        return
    # `auth: none` keeps every listener on loopback, the worker's too; `node_auth: none` the worker's
    for mode in ("auth", listener.mode):
        if config[mode] == "none":
            raise BadConfig(f"{mode} none needs {listener.host} on loopback, and {host} is not")
    if config[listener.cert] is None and not proxy:
        raise BadConfig(f"{listener.cert} is missing: {listener.host} {host} is not on loopback")


def check_worker_combinations(config: dict[str, Any]) -> None:
    """Refuse what Decisions 6-8 forbid of the worker listener, naming the key."""
    _check_listener(config, _WORKER)


def check_api_combinations(config: dict[str, Any]) -> None:
    """Refuse what Decisions 6 and 8 forbid of the API listener, naming the key."""
    _check_listener(config, _API)


def check_combinations(config: dict[str, Any]) -> None:
    """Refuse what Decisions 6-8 forbid of either listener."""
    check_worker_combinations(config)
    check_api_combinations(config)
