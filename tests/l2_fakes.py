"""A fake docker daemon for the L2 harness's component tests: it answers the docker CLI argv the
harness builds, keeps containers, networks, volumes and images per endpoint, and records every
command. No docker, no network, no sleeping."""

from __future__ import annotations

import json
import time

from ralphd.testing.l2.docker import Docker, Result
from ralphd.testing.l2.placement import Placement

VALUE_FLAGS = {"--name", "--network", "--network-alias", "--memory", "--label", "--mount",
               "-p", "-e", "--cpuset-cpus", "--entrypoint"}
# An image ref's role: what follows the registry path or the local prefix, without the tag.
LOCAL_PREFIX = "ralphd-l2-"


class FakeDaemon:
    """One fake per test, holding every endpoint's state (keyed by the --host value)."""

    def __init__(self, arch: dict[str, str] | None = None, bases: dict[str, str] | None = None):
        self.arch = arch or {}                  # host -> uname-style architecture
        self.bases = bases or {}                # base image ref -> digest
        self.registry: dict[str, set[str]] = {}  # ref -> platforms of its manifest list
        self.state: dict[str, dict] = {}
        self.log: list[tuple[str, list[str]]] = []   # (host, args after docker [--host H])
        self.fail: list = []                    # predicates (host, args) -> Result | None
        self.refuse_rm = False                  # leave objects behind: a daemon that ignores rm
        self.workers_online = 2
        self.outcome = "succeeded"              # what a fake `l2client submit` reports
        self.controller: dict[str, object] = {}  # GET path -> body, for `l2client get`
        self.git_logs: dict[str, str] = {}      # bare repo name -> `git log` stdout
        self.worker_labels: dict[str, set[str]] = {}
        self.routes: dict[str, dict] = {}       # fault proxy route name -> {port, mode, target}
        self.calls: list[dict] = []             # l2client and faultproxy calls, in order
        self.image_volumes: dict[str, list[str]] = {}   # image role -> the VOLUMEs it declares
        self.timeouts: list[tuple[list[str], float]] = []   # every command's subprocess bound
        self._n = 0

    # ---- the runner ---------------------------------------------------------------------
    def runner(self, argv: list[str], stdin: str | None, timeout: float) -> Result:
        args = argv[1:]
        host = ""
        if args[:1] == ["--host"]:
            host, args = args[1], args[2:]
        self.log.append((host, args))
        self.timeouts.append((args, timeout))
        for pred in self.fail:
            res = pred(host, args)
            if res is not None:
                return res
        st = self.state.setdefault(host, {"containers": {}, "networks": {}, "volumes": {},
                                          "images": set()})
        return self._dispatch(host, st, args)

    def factory(self, endpoint: str, key: str) -> Docker:
        return Docker(endpoint, key=key, runner=self.runner)

    def docker_for(self, placement: Placement):
        def make(endpoint: str, key: str) -> Docker:
            return Docker(endpoint, key=key, runner=self.runner, redact=placement.redact)
        return make

    def _id(self) -> str:
        self._n += 1
        return f"{self._n:012x}"

    # ---- commands -----------------------------------------------------------------------
    def _dispatch(self, host: str, st: dict, a: list[str]) -> Result:
        if a[0] == "info":
            return Result(0, f"linux {self.arch.get(host, 'x86_64')}\n")
        if a[:2] == ["image", "inspect"]:
            ref = a[-1]
            if "--format" in a and "Config.Volumes" in a[a.index("--format") + 1]:
                if ref not in st["images"]:
                    return Result(1, "", "No such image")
                role = ref.rpartition(":")[0].rpartition("/")[2].removeprefix(LOCAL_PREFIX)
                declared = {path: {} for path in self.image_volumes.get(role, [])}
                return Result(0, json.dumps(declared or None) + "\n")
            if "--format" in a:
                fmt = a[a.index("--format") + 1]
                if ref in self.bases:
                    return Result(0, (json.dumps([f"{ref.split(':')[0]}@{self.bases[ref]}"])
                                      if "RepoDigests" in fmt else "sha256:id") + "\n")
                return Result(1, "", "No such image")
            return Result(0) if ref in st["images"] else Result(1, "", "No such image")
        if a[0] == "pull":
            ref = a[-1]
            if "/l2/" in ref:                    # a registry image: the tag must serve the platform
                plats = self.registry.get(ref)
                want = a[a.index("--platform") + 1] if "--platform" in a else None
                if plats is None or (want and want not in plats):
                    return Result(1, "", f"{ref}: not found")
            st["images"].add(ref)
            return Result(0)
        if a[0] == "build":
            st["images"].add(a[a.index("-t") + 1])
            return Result(0)
        if a[:3] == ["buildx", "imagetools", "inspect"]:
            plats = self.registry.get(a[-1])
            if plats is None:
                return Result(1, "", "not found")
            return Result(0, json.dumps({"manifests": [
                {"platform": {"os": p.split("/")[0], "architecture": p.split("/")[1]},
                 "digest": f"sha256:{p.replace('/', '-')}-{a[-1]}"}
                for p in sorted(plats)]}))
        if a[:3] == ["buildx", "imagetools", "create"]:
            plats = set()
            for src in a[a.index("-t") + 2:]:
                if "@" in src:
                    plats.add(src.partition("@sha256:")[2].partition("-")[0] + "/"
                              + src.partition("@sha256:")[2].partition("-")[2].partition("-")[0])
                else:
                    plats |= self.registry.get(src, set())
            self.registry[a[a.index("-t") + 1]] = plats
            return Result(0)
        if a[:2] == ["manifest", "inspect"]:
            return Result(1, "", "no such manifest")
        if a[:2] == ["buildx", "build"]:
            ref = a[a.index("-t") + 1]
            self.registry[ref] = set(a[a.index("--platform") + 1].split(","))
            st["images"].add(ref)
            return Result(0)
        if a[:2] == ["network", "create"]:
            return self._create(st["networks"], a)
        if a[:2] == ["volume", "create"]:
            res = self._create(st["volumes"], a)
            return Result(0, a[-1] + "\n") if res.returncode == 0 else res
        if a[0] == "run":
            return self._run(st, a)
        if a[0] == "create":
            return self._run(st, a, state="created")
        if a[0] in ("start", "stop", "restart"):
            return self._lifecycle(st, a)
        if a[:2] in (["network", "connect"], ["network", "disconnect"]):
            return self._network(st, a)
        if a[0] == "port":
            return Result(0, "0.0.0.0:49153\n")
        if a[0] == "exec":
            return self._exec(a)
        if a[0] == "ps":
            return self._ls(st["containers"], a)
        if a[:2] == ["network", "ls"]:
            return self._ls(st["networks"], a)
        if a[:2] == ["volume", "ls"]:
            return self._ls(st["volumes"], a)
        if a[0] == "rm":
            return self._rm(st["containers"], [x for x in a[1:] if not x.startswith("-")])
        if a[:2] == ["network", "rm"]:
            return self._rm(st["networks"], a[2:])
        if a[:2] == ["volume", "rm"]:
            return self._rm(st["volumes"], [x for x in a[2:] if not x.startswith("-")])
        return Result(1, "", f"fake daemon: unsupported {a}")

    def _exec(self, a: list[str]) -> Result:
        """``docker exec [-i] [-d] [-e K=V]... NAME cmd...``: l2client, the fault proxy and a few
        shell commands the harness runs, answered the way the real ones answer."""
        i, env = 1, {}
        while a[i].startswith("-"):
            if a[i] == "-e":
                k, _, v = a[i + 1].partition("=")
                env[k] = v
                i += 1
            i += 1
        name, cmd = a[i], a[i + 1:]
        text = " ".join(cmd)
        call = {"name": name, "cmd": cmd, "env": env}
        if "l2client.py" in text:
            sub = cmd[cmd.index("/app/l2client.py") + 1:]
            self.calls.append({**call, "kind": "l2client", "sub": sub})
            return self._l2client(sub, env)
        if "faultproxy.py" in text:
            self.calls.append({**call, "kind": "faultproxy"})
            return self._faultproxy(cmd)
        if cmd[:1] == ["git"] and "log" in cmd:
            repo = cmd[2].rstrip("/").rpartition("/")[2]
            return Result(0, self.git_logs.get(repo, "seed\n"))
        self.calls.append({**call, "kind": "exec"})
        return Result(0, json.dumps({"status": 200, "body": {}}) + "\n")

    def _l2client(self, sub: list[str], env: dict) -> Result:
        if sub[0] == "wait-workers":
            return Result(0, json.dumps({"online": ["worker-1", "worker-2"][
                :self.workers_online]}) + "\n")
        if sub[0] == "labels":
            held = self.worker_labels.setdefault(sub[1], set())
            for i, x in enumerate(sub):
                if x == "--add":
                    held.add(sub[i + 1])
                if x == "--remove":
                    held.discard(sub[i + 1])
            return Result(0, json.dumps({"worker_id": sub[1], "labels": sorted(held)}) + "\n")
        route = self._route_of(env)
        if route is not None and route["mode"] != "pass":
            return Result(3, json.dumps({"fault": True, "error": "ConnectError: faulted"}) + "\n")
        if sub[0] == "submit":
            return Result(0, json.dumps({"kind": self.outcome, "state": self.outcome}) + "\n")
        if sub[0] == "get":
            path = sub[1]
            body = self.controller.get(path, {})
            if path == "/workers":
                body = {"online": ["worker-1"], "labels": {
                    w: sorted(v) for w, v in self.worker_labels.items()}}
            return Result(0, json.dumps({"status": 200, "body": body}) + "\n")
        return Result(0, json.dumps({"status": 200, "body": {}}) + "\n")

    def _route_of(self, env: dict) -> dict | None:
        base = env.get("L2_CONTROLLER", "")
        for r in self.routes.values():
            if base == f"http://127.0.0.1:{r['port']}":
                return r
        return None

    def _faultproxy(self, cmd: list[str]) -> Result:
        sub = cmd[cmd.index("/app/faultproxy.py") + 1:]
        if sub[0] == "serve":
            return Result(0)
        words = sub[2:]               # ctl PORT <words>
        if words[0] == "route":
            self.routes[words[1]] = {"port": 40000 + len(self.routes), "mode": "pass",
                                     "target": words[2]}
            return Result(0, f"ok {self.routes[words[1]]['port']}\n")
        if words[0] == "mode":
            self.routes[words[1]]["mode"] = words[2]
            return Result(0, f"ok {words[2]}\n")
        return Result(0, json.dumps(self.routes) + "\n")

    @staticmethod
    def _labels(a: list[str]) -> dict[str, str]:
        out = {}
        for i, x in enumerate(a):
            if x in ("--label", "-l") and i + 1 < len(a):
                k, _, v = a[i + 1].partition("=")
                out[k] = v
        return out

    def _create(self, table: dict, a: list[str]) -> Result:
        oid = a[-1] if a[0] == "volume" else self._id()
        table[oid] = {"labels": self._labels(a), "name": a[-1]}
        return Result(0, oid + "\n")

    def _run(self, st: dict, a: list[str], state: str = "running") -> Result:
        i, flags, name = 1, {}, ""
        while i < len(a):
            if a[i] in VALUE_FLAGS:
                flags.setdefault(a[i], []).append(a[i + 1])
                i += 2
            elif a[i].startswith("-"):
                i += 1
            else:
                break
        name = flags["--name"][0]
        if "--rm" in a[:i]:                     # run to its end and gone
            return Result(0)
        oid = self._id()
        networks = {net: set(flags.get("--network-alias", []))
                    for net in flags.get("--network", [])}
        st["containers"][oid] = {"labels": self._labels(a), "name": name, "ref": a[i],
                                 "flags": flags, "args": a[i + 1:], "state": state,
                                 "networks": networks, "starts": int(state == "running")}
        return Result(0, oid + "\n")

    def _lifecycle(self, st: dict, a: list[str]) -> Result:
        """``docker start|stop|restart ID``; ``start -a`` runs a created container to its end."""
        box = st["containers"].get(a[-1])
        if box is None:
            return Result(1, "", f"No such container: {a[-1]}")
        if a[0] != "stop":
            box["starts"] += 1
        box["state"] = "exited" if a[0] == "stop" or "-a" in a else "running"
        return Result(0, a[-1] + "\n")

    def _network(self, st: dict, a: list[str]) -> Result:
        """``docker network connect [--alias A] NET ID`` and ``network disconnect NET ID``."""
        net, cid = a[-2], a[-1]
        box = st["containers"].get(cid)
        if box is None or net not in st["networks"]:
            return Result(1, "", f"No such container or network: {cid} {net}")
        name = st["networks"][net]["name"]
        if (name in box["networks"]) == (a[1] == "connect"):
            return Result(1, "", f"{cid}: cannot {a[1]} network {name}")
        if a[1] == "disconnect":
            del box["networks"][name]
        else:
            box["networks"][name] = {a[i + 1] for i, x in enumerate(a) if x == "--alias"}
        return Result(0)

    def _ls(self, table: dict, a: list[str]) -> Result:
        want = [a[i + 1].removeprefix("label=") for i, x in enumerate(a) if x == "--filter"]
        rows = []
        for oid, obj in table.items():
            labels = obj["labels"]
            if all((w.partition("=")[0] in labels and (
                    "=" not in w or labels[w.partition("=")[0]] == w.partition("=")[2]))
                   for w in want):
                rows.append("\t".join([oid, labels.get("ralphd.ci", ""),
                                       labels.get("ralphd.ci.owner", ""),
                                       labels.get("ralphd.ci.created", "")]))
        return Result(0, "\n".join(rows) + ("\n" if rows else ""))

    def _rm(self, table: dict, ids: list[str]) -> Result:
        if not self.refuse_rm:
            for i in ids:
                table.pop(i, None)
        return Result(0)

    # ---- inspection ---------------------------------------------------------------------
    def objects(self, host: str | None = None) -> list[tuple[str, str, str, dict]]:
        """(host, kind, id, labels) of everything the daemons hold."""
        out = []
        for h, st in self.state.items():
            if host is not None and h != host:
                continue
            for kind in ("containers", "networks", "volumes"):
                out += [(h, kind, oid, o["labels"]) for oid, o in st[kind].items()]
        return out

    def commands(self, *prefix: str) -> list[tuple[str, list[str]]]:
        return [(h, a) for h, a in self.log if a[:len(prefix)] == list(prefix)]


def old_object(daemon: FakeDaemon, host: str, kind: str, oid: str, attempt: str, owner: str,
               age_s: float) -> None:
    st = daemon.state.setdefault(host, {"containers": {}, "networks": {}, "volumes": {},
                                        "images": set()})
    st[kind][oid] = {"name": oid, "labels": {
        "ralphd.ci": attempt, "ralphd.ci.owner": owner,
        "ralphd.ci.created": str(int(time.time() - age_s))}}
