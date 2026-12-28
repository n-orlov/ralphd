"""How a command of the client ends: its exit codes, and the one exception that carries one."""

from __future__ import annotations

DONE = 0
REFUSED = 1  # by the controller or by the client, or the run failed or was aborted
USAGE = 2  # an argument, a context or a local file that does not do
DENIED = 3  # not authenticated, or not allowed
UNREACHABLE = 4  # no controller answered, or the history is unavailable
UNKNOWN = 5  # the outcome of a write is not known
TIMEOUT = 124  # ``--timeout`` passed
INTERRUPTED = 130  # by the user, as a shell says it


class Failed(Exception):
    """A command that ends with `code`, saying `message`. The message holds nothing of a token."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


class Lost(Failed):
    """A controller that was not reached, or a connection that gave no whole answer: asked again, it may
    give one."""


class Refusal(Failed):
    """A request that the controller refused, with what it said."""

    def __init__(self, code: int, message: str, status: int, document: dict) -> None:
        super().__init__(code, message)
        self.status = status
        self.document = document
