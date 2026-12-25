"""What only the distributed L2 stack asks of a fake docker daemon: ``create`` with an entrypoint,
a ``start -a`` that runs what was created to its end, an image's declared volumes, the volume the
daemon makes for each of those a container mounts nothing on, and each command's subprocess bound.

``DistStackDaemon`` extends a fake that dispatches the docker argv and runs containers; the class
that combines the two names it: ``class Daemon(DistStackDaemon, TheFake)``."""

from __future__ import annotations

import csv
import io
import json
import posixpath
import re

from ralphd.testing.l2.docker import Result

# An image ref's role: what follows the registry path or the local prefix, without the tag.
LOCAL_PREFIX = "ralphd-l2-"


def _role(ref: str) -> str:
    return ref.rpartition(":")[0].rpartition("/")[2].removeprefix(LOCAL_PREFIX)


def _clean(path: str) -> str:
    """A mount point as the daemon reads it."""
    return posixpath.normpath(re.sub("^/+", "/", path))


def _mount(value: str) -> dict:
    """One ``--mount`` value as ``docker inspect`` lists it under ``Mounts``, read as the command
    line reads it (one line of CSV that drops the CR of a CRLF, no value with whitespace around it)
    and then as the daemon does (an absolute destination other than ``/``, cleaned). Raises
    ``ValueError`` with the refusal."""
    line = io.StringIO(value.replace("\r\n", "\n"), newline="")
    keys = dict(field.partition("=")[::2] for field in next(csv.reader(line, strict=True)))
    if any(x != x.strip() for x in keys.values()):
        raise ValueError("value should not have whitespace")
    if not keys["dst"].startswith("/"):
        raise ValueError(f"invalid mount path: {keys['dst']!r} mount path must be absolute")
    destination = _clean(keys["dst"])
    if destination == "/":
        raise ValueError("invalid specification: destination can't be '/'")
    return {"Type": keys["type"], "Name": keys.get("src", ""), "Destination": destination}


class DistStackDaemon:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.image_volumes: dict[str, list[str]] = {}       # image role -> the VOLUMEs it declares
        self.timeouts: list[tuple[list[str], float]] = []   # every command's subprocess bound

    def runner(self, argv: list[str], stdin: str | None, timeout: float) -> Result:
        args = argv[3:] if argv[1:2] == ["--host"] else argv[1:]
        self.timeouts.append((args, timeout))
        return super().runner(argv, stdin, timeout)

    def _dispatch(self, host: str, st: dict, a: list[str]) -> Result:
        if a[:2] == ["image", "inspect"] and "--format" in a \
                and "Config.Volumes" in a[a.index("--format") + 1]:
            return self._declared_volumes(st, a[-1])
        if a[0] == "create":
            return self.create(st, a)
        res = super()._dispatch(host, st, a)
        if a[:2] == ["start", "-a"] and res.returncode == 0:
            st["containers"][a[-1]]["state"] = "exited"
        return res

    def _declared_volumes(self, st: dict, ref: str) -> Result:
        if ref not in st["images"]:
            return Result(1, "", "No such image")
        declared = {path: {} for path in self.image_volumes.get(_role(ref), [])}
        return Result(0, json.dumps(declared or None) + "\n")

    def create(self, st: dict, a: list[str]) -> Result:
        """``docker create``: the container ``run`` would make, not yet started."""
        argv, entrypoint = list(a), None
        if "--entrypoint" in argv:          # ahead of the image, which it would be taken for
            i = argv.index("--entrypoint")
            entrypoint = argv[i + 1]
            del argv[i:i + 2]
        res = self._run(st, argv)
        if res.returncode != 0:
            return res
        box = st["containers"][res.stdout.strip()]
        box.update(state="created", starts=0)
        if entrypoint is not None:
            box["flags"]["--entrypoint"] = [entrypoint]
        return res

    def _run(self, st: dict, a: list[str]) -> Result:
        try:
            mounts = [_mount(a[i + 1]) for i, flag in enumerate(a) if flag == "--mount"]
        except ValueError as exc:                       # refused before anything is made
            return Result(1, "", str(exc))
        covered = {mount["Destination"] for mount in mounts}
        if len(covered) < len(mounts):
            return Result(1, "", "Duplicate mount point")
        res = super()._run(st, a)
        box = st["containers"][res.stdout.strip()]
        flags = box["flags"]
        for path in sorted({_clean(x) for x in self.image_volumes.get(_role(box["ref"]), [])}):
            if path not in covered:                     # the daemon's own volume: no label on it
                name = self._id()
                st["volumes"][name] = {"labels": {}, "name": name}
                mounts.append({"Type": "volume", "Name": name, "Destination": path})
        box["mounts"] = mounts
        box.update(state="running", starts=1, networks={
            net: set(flags.get("--network-alias", [])) for net in flags.get("--network", [])})
        return res
