"""The TLS context of a listener, from the certificate and key its configuration names (PRD Decision 8).

``uvicorn`` makes it, so that the files are loaded as the library that serves them loads them.
"""

from __future__ import annotations

import ssl

from ralphd.dist.controller.config import BadConfig

# a passphrase that opens no key, or the library would ask the terminal for one
_NO_PASSPHRASE = "\0"


def server_context(config: dict[str, object], cert: str, key: str) -> ssl.SSLContext | None:
    """The context of the files the keys `cert` and `key` name, ``None`` when they are left out.

    Files that cannot be loaded, and a key that asks for a passphrase, are `BadConfig` naming both keys.
    """
    if config.get(cert) is None:  # a composition of its own may name none
        return None
    # imported here: a controller without a certificate needs no server library
    from uvicorn.config import create_ssl_context

    try:
        return create_ssl_context(
            str(config[cert]), str(config[key]), _NO_PASSPHRASE, ssl.PROTOCOL_TLS_SERVER, ssl.CERT_NONE,
            None, None,
        )
    except (OSError, ValueError) as exc:
        raise BadConfig(f"{cert} and {key} cannot be used: {exc}") from None
