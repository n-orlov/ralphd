"""What only the distributed L2 stack asks of a fake docker daemon: ``create`` with an entrypoint,
the same create as a request over ``docker system dial-stdio``, a ``start -a`` that runs what was
created to its end, an image's declared volumes, the volume the daemon makes for each of those a
container mounts nothing on, what no process can be given as an argument, and each command's
subprocess bound.

``DistStackDaemon`` extends a fake that dispatches the docker argv and runs containers; the class
that combines the two names it: ``class Daemon(DistStackDaemon, TheFake)``."""

from __future__ import annotations

import csv
import errno
import io
import json
import posixpath
import re
from urllib.parse import parse_qs, urlsplit

from ralphd.testing.l2.docker import Result, label_args

# An image ref's role: what follows the registry path or the local prefix, without the tag.
LOCAL_PREFIX = "ralphd-l2-"
ARGUMENT_LIMIT = 128 * 1024     # bytes, the NUL at its end included: Linux's bound for one argument
EXEC_BUDGET = 2 * 1024 * 1024   # bytes: what an 8 MiB stack leaves all arguments together
READ_AHEAD = 4096               # how far past a request's body the daemon may have read already
API_MOUNT = "--api-mount"       # one entry of a request's Mounts, as a fake `create` lists it


def _role(ref: str) -> str:
    return ref.rpartition(":")[0].rpartition("/")[2].removeprefix(LOCAL_PREFIX)


def _clean(path: str) -> str:
    """A mount point as the daemon reads it."""
    return posixpath.normpath(re.sub("^/+", "/", path))


def _mount(value: str) -> dict:
    """One ``--mount`` value as the command line reads it: one line of CSV that drops the CR of a
    CRLF, no value with whitespace around it. Raises ``ValueError`` with the refusal."""
    line = io.StringIO(value.replace("\r\n", "\n"), newline="")
    keys = dict(field.partition("=")[::2] for field in next(csv.reader(line, strict=True)))
    if any(x != x.strip() for x in keys.values()):
        raise ValueError("value should not have whitespace")
    return {"Type": keys["type"], "Source": keys.get("src", ""), "Target": keys["dst"]}


def _placed(mount: dict) -> dict:
    """A mount asked of the daemon as ``docker inspect`` lists it under ``Mounts``, its destination
    cleaned. One that is not absolute or is ``/``, a backslash read as a slash for both, raises
    ``ValueError`` with the refusal."""
    read = mount["Target"].replace("\\", "/")
    if not read.startswith("/"):
        raise ValueError(f"invalid mount path: {mount['Target']!r} mount path must be absolute")
    if _clean(read) == "/":
        raise ValueError("invalid specification: destination can't be '/'")
    return {"Type": mount["Type"], "Name": mount.get("Source", ""),
            "Destination": _clean(mount["Target"])}


def _requested(sent: str) -> list[str] | None:
    """The ``create`` that a request sent over ``dial-stdio`` stands for, or None when the input ends
    where the daemon sees it end while it answers, and gives the request up."""
    head, _, rest = sent.partition("\r\n\r\n")
    first, *headers = head.split("\r\n")
    method, target, _version = first.split(" ")
    url = urlsplit(target)
    if (method, url.path) != ("POST", "/containers/create"):
        raise AssertionError(f"fake daemon: unsupported request {first!r}")
    length = int(dict(line.split(": ", 1) for line in headers)["Content-Length"])
    if len(rest) - length <= READ_AHEAD:
        return None
    asked = json.loads(rest[:length])
    [name], [entrypoint] = parse_qs(url.query)["name"], asked["Entrypoint"]
    host = asked["HostConfig"]
    return ["create", "--name", name, "--network", host["NetworkMode"],
            *[x for mount in host["Mounts"] for x in (API_MOUNT, json.dumps(mount))],
            *label_args("--label", asked["Labels"]), "--entrypoint", entrypoint, asked["Image"],
            *asked["Cmd"]]


def _answer(status: str, body: dict | None) -> Result:
    """The daemon's answer to a request, as the command's output reads in text mode."""
    text = json.dumps(body) if body is not None else ""
    return Result(0, f"HTTP/1.1 {status}\nContent-Length: {len(text)}\n\n{text}")


class DistStackDaemon:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.image_volumes: dict[str, list[str]] = {}       # image role -> the VOLUMEs it declares
        self.timeouts: list[tuple[list[str], float]] = []   # every command's subprocess bound
        # what this host's exec takes of one command's arguments, their NULs and pointers included;
        # a small stack limit or a large environment lowers it
        self.exec_budget = EXEC_BUDGET

    def runner(self, argv: list[str], stdin: str | None, timeout: float) -> Result:
        args = argv[3:] if argv[1:2] == ["--host"] else argv[1:]
        self.timeouts.append((args, timeout))
        if any("\0" in x for x in argv):
            raise ValueError("embedded null byte")
        sizes = [len(x.encode()) + 1 for x in argv]
        if max(sizes) > ARGUMENT_LIMIT or sum(sizes) + 8 * len(argv) > self.exec_budget:
            raise OSError(errno.E2BIG, "Argument list too long", "docker")
        if args != ["system", "dial-stdio"]:
            return super().runner(argv, stdin, timeout)
        create = _requested(stdin or "")                # logged, and failed by a test, as a create
        if create is None:
            return _answer("499 status code 499", None)
        res = super().runner([*argv[:len(argv) - len(args)], *create], None, timeout)
        return (_answer("201 Created", {"Id": res.stdout.strip(), "Warnings": []})
                if res.returncode == 0 else _answer("400 Bad Request", {"message": res.stderr}))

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
            mounts = [_placed(_mount(a[i + 1]) if flag == "--mount" else json.loads(a[i + 1]))
                      for i, flag in enumerate(a) if flag in ("--mount", API_MOUNT)]
        except ValueError as exc:                       # refused before anything is made
            return Result(1, "", str(exc))
        while API_MOUNT in a:                           # no flag of the fake this extends
            i = a.index(API_MOUNT)
            a = a[:i] + a[i + 2:]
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
