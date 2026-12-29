"""Which controller a command asks, and with which credential (PRD G.1).

The controller is ``--controller``, a URL or a context's name, else ``RALPHD_CONTROLLER``, else the current
context. The credential is the file of ``--token-file``, else ``RALPHD_TOKEN``, else the context's file.
The context of a URL is the current one, and it holds for that URL only when it is the context's own: a
context's token is not sent to another URL [``token_stays_with_context``], and neither its CA file nor the
controller id it remembers is used there.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field

from ralphd.dist.client import connection, contexts
from ralphd.dist.client.failure import USAGE, Failed
from ralphd.dist.protocol import seam

CONTROLLER_ENV = "RALPHD_CONTROLLER"
TOKEN_ENV = "RALPHD_TOKEN"
MAX_TOKEN_BYTES = 4096  # no token is near it


@dataclass(frozen=True)
class Target:
    address: connection.Address
    ca_file: str | None = None
    token: str | None = field(default=None, repr=False)
    context: str | None = None  # whose URL `address` is: its remembered controller id is checked
    url: str | None = None  # and as that context holds it


def select(env: Mapping[str, str], controller: str | None, token_file: str | None) -> Target:
    """`controller` and `token_file` are the options' values, `None` when left out."""
    store = contexts.load(env)
    spec = env.get(CONTROLLER_ENV) if controller is None else controller
    name = store.current
    if spec is None:
        if name is None:
            raise Failed(USAGE, f"no controller: give --controller, set {CONTROLLER_ENV} or `context use` one")
    elif "://" not in spec:
        if spec not in store.contexts:
            raise Failed(USAGE, "--controller names no context and is no URL")
        name, spec = spec, None
    held = None if name is None else store.contexts[name]
    to = connection.address(spec if spec is not None else held.url)
    own = held is not None and (spec is None or connection.address(held.url) == to)

    token = None
    if token_file is not None:
        token = token_of_file(token_file)
    elif (value := env.get(TOKEN_ENV)) is not None:
        token = checked(value.strip(), TOKEN_ENV)
    elif held is not None and held.token_file is not None:
        if own or not seam.enabled("token_stays_with_context"):
            token = token_of_file(held.token_file)

    if not own:
        return Target(to, token=token)
    return Target(to, held.ca_file, token, name, held.url)


def checked(text: str, source: str) -> str:
    """`text` as a token, else a refusal that says where it was found and nothing of what was there."""
    if not text or len(text) > MAX_TOKEN_BYTES or not all("!" <= one <= "~" for one in text):
        raise Failed(USAGE, f"{source} holds no token")
    return text


def token_of_file(path: str) -> str:
    """The token of a regular file that is closed to group and others."""
    try:
        handle = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(handle, "rb") as found:
            mode = os.fstat(found.fileno()).st_mode
            if not stat.S_ISREG(mode):
                raise Failed(USAGE, f"the token file {path} is no file")
            if stat.S_IMODE(mode) & (stat.S_IRWXG | stat.S_IRWXO):
                raise Failed(
                    USAGE, f"the token file {path} is open to group or others (mode {stat.S_IMODE(mode):04o})"
                )
            text = found.read(MAX_TOKEN_BYTES + 1).decode("ascii", "replace").strip()
    except OSError as error:
        raise Failed(USAGE, f"the token file {path} cannot be read: {error.strerror}") from None
    return checked(text, path)
