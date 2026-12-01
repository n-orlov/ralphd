"""The harness drives docker only through the ``docker`` CLI, one endpoint per call (``--host``),
so an ``ssh://`` endpoint behaves exactly like the local socket.

Every command, and every error the CLI answers with, passes through the placement's redaction
before it reaches a log or a record: a record names the placement key (``endpoint:b``), never the
host behind it.
"""
from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass

LABEL = "ralphd.ci"
ROLE_LABEL = "ralphd.ci.role"
OWNER_LABEL = "ralphd.ci.owner"
CREATED_LABEL = "ralphd.ci.created"
LOCAL = ("", "local")


class DockerError(RuntimeError):
    pass


class DockerTimeout(DockerError):
    pass


@dataclass
class Result:
    returncode: int
    stdout: str = ""
    stderr: str = ""


# A runner takes the full argv (``docker`` first), the stdin text and a timeout, and returns a
# Result. The default shells out; a test hands in a fake daemon's.
Runner = Callable[[list[str], str | None, float], Result]


def shell_runner(argv: list[str], stdin: str | None, timeout: float) -> Result:
    try:
        p = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise DockerTimeout(f"timed out after {timeout:g}s") from exc
    return Result(p.returncode, p.stdout, p.stderr)


class Docker:
    """One docker endpoint. ``key`` is the placement key that stands for it in every record."""

    def __init__(self, endpoint: str = "", *, key: str = "local", runner: Runner | None = None,
                 redact: Callable[[str], str] | None = None,
                 emit: Callable[..., None] | None = None):
        self.endpoint = endpoint
        self.key = key
        self._runner = runner or shell_runner
        self._redact = redact or (lambda s: s)
        self._emit = emit

    def argv(self, *args: str) -> list[str]:
        host = [] if self.endpoint in LOCAL else ["--host", self.endpoint]
        return ["docker", *host, *args]

    def run(self, *args: str, input: str | None = None, check: bool = True,
            timeout: float = 900) -> Result:
        if self._emit:
            self._emit("docker", endpoint=f"endpoint:{self.key}", argv=list(args))
        try:
            r = self._runner(self.argv(*args), input, timeout)
        except DockerTimeout as exc:
            raise DockerTimeout(self._redact(
                f"docker {' '.join(args)[:300]} on endpoint:{self.key}: {exc}")) from None
        if check and r.returncode != 0:
            raise DockerError(self._redact(
                f"docker {' '.join(args)[:300]} on endpoint:{self.key}: rc={r.returncode}\n"
                f"{r.stderr[-2000:]}"))
        return r

    def out(self, *args: str, **kw) -> str:
        return self.run(*args, **kw).stdout.strip()

    def ok(self, *args: str, timeout: float = 120) -> bool:
        return self.run(*args, check=False, timeout=timeout).returncode == 0

    def json(self, *args: str):
        return json.loads(self.out(*args))


DockerFactory = Callable[[str, str], Docker]


def label_args(flag: str, labels: dict[str, str]) -> list[str]:
    out: list[str] = []
    for k, v in labels.items():
        out += [flag, f"{k}={v}"]
    return out


def lines(text: str) -> Sequence[str]:
    return [x for x in text.split("\n") if x.strip()]
