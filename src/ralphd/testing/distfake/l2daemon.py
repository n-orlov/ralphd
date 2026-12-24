"""What only the distributed L2 stack asks of a fake docker daemon: ``create`` with an entrypoint,
a ``start -a`` that runs what was created to its end, an image's declared volumes and each command's
subprocess bound.

``DistStackDaemon`` extends a fake that dispatches the docker argv and runs containers; the class
that combines the two names it: ``class Daemon(DistStackDaemon, TheFake)``."""

from __future__ import annotations

import json

from ralphd.testing.l2.docker import Result

# An image ref's role: what follows the registry path or the local prefix, without the tag.
LOCAL_PREFIX = "ralphd-l2-"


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
        role = ref.rpartition(":")[0].rpartition("/")[2].removeprefix(LOCAL_PREFIX)
        declared = {path: {} for path in self.image_volumes.get(role, [])}
        return Result(0, json.dumps(declared or None) + "\n")

    def create(self, st: dict, a: list[str]) -> Result:
        """``docker create``: the container ``run`` would make, not yet started."""
        argv, entrypoint = list(a), None
        if "--entrypoint" in argv:          # ahead of the image, which it would be taken for
            i = argv.index("--entrypoint")
            entrypoint = argv[i + 1]
            del argv[i:i + 2]
        res = self._run(st, argv)
        box = st["containers"][res.stdout.strip()]
        box.update(state="created", starts=0)
        if entrypoint is not None:
            box["flags"]["--entrypoint"] = [entrypoint]
        return res

    def _run(self, st: dict, a: list[str]) -> Result:
        res = super()._run(st, a)
        box = st["containers"][res.stdout.strip()]
        flags = box["flags"]
        box.update(state="running", starts=1, networks={
            net: set(flags.get("--network-alias", [])) for net in flags.get("--network", [])})
        return res
