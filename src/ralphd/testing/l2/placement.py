"""Placement: which docker endpoint runs which role, and how roles on different endpoints reach
one another.

It is loaded from the file ``RALPHD_L2_PLACEMENT`` names and defaults to local-only: every role
on the local daemon, reaching one another by container name on the stack's own network. ``reach``
is site-provided: the port is read back after a container starts and the harness never computes an
address. A registry is optional; with none, images live in each endpoint's own daemon.

File shape (YAML)::

    endpoints: {a: "unix:///var/run/docker.sock", b: "ssh://<user>@<host>"}
    roles: {controller: a, cli: a, git: a, worker-1: a, worker-2: b}
    reach: {controller: {publish: "<address>:0"}, git: {publish: "<address>:0"}}
    registry: "<host>:<port>"        # optional, as seen from each endpoint
"""
from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import yaml

ENV = "RALPHD_L2_PLACEMENT"
# The registry the images are pushed to and pulled from, when the placement names none (a CI
# parameter: the Prepare stage pushes and the stages on other agents pull). Unset: no registry.
REGISTRY_ENV = "RALPHD_L2_REGISTRY"
ROLES = ("controller", "cli", "git", "worker-1", "worker-2")
WORKERS = ("worker-1", "worker-2")
LOCAL_NAMES = ("", "all-local")


@dataclass
class Placement:
    endpoints: dict[str, str]
    roles: dict[str, str]
    reach: dict[str, dict] = field(default_factory=dict)
    registry: str | None = None
    source: str = "all-local"

    # ---- construction -------------------------------------------------------------------
    @classmethod
    def local(cls) -> Placement:
        return cls(endpoints={"local": ""}, roles=dict.fromkeys(ROLES, "local"))

    @classmethod
    def load(cls, path: str | None = None, env: Mapping[str, str] | None = None) -> Placement:
        """``path``, else the file ``RALPHD_L2_PLACEMENT`` names, else all-local."""
        env = os.environ if env is None else env
        path = path if path is not None else env.get(ENV, "")
        if path in LOCAL_NAMES:
            placement = cls.local()
        else:
            with open(path) as fh:
                doc = yaml.safe_load(fh) or {}
            placement = cls.from_doc(doc, source=os.path.basename(path))
        if not placement.registry and env.get(REGISTRY_ENV):
            placement.registry = env[REGISTRY_ENV].strip() or None
        return placement

    @classmethod
    def from_doc(cls, doc: dict, source: str = "inline") -> Placement:
        endpoints = {str(k): str(v) for k, v in (doc.get("endpoints") or {}).items()}
        roles = {str(k): str(v) for k, v in (doc.get("roles") or {}).items()}
        missing = set(ROLES) - set(roles)
        if missing:
            raise ValueError(f"placement {source}: roles missing {sorted(missing)}")
        for role, ep in roles.items():
            if ep not in endpoints:
                raise ValueError(f"placement {source}: role {role} on unknown endpoint {ep}")
        registry = doc.get("registry") or (doc.get("images") or {}).get("registry") or None
        return cls(endpoints=endpoints, roles=roles, reach=dict(doc.get("reach") or {}),
                   registry=registry, source=source)

    # ---- lookups ------------------------------------------------------------------------
    def endpoint_name(self, role: str) -> str:
        return self.roles[role]

    def endpoint_of(self, role: str) -> str:
        return self.endpoints[self.roles[role]]

    def same_endpoint(self, a: str, b: str) -> bool:
        return self.roles[a] == self.roles[b]

    def used_endpoints(self) -> list[str]:
        return sorted(set(self.roles.values()))

    def roles_on(self, endpoint: str) -> list[str]:
        return [r for r in ROLES if self.roles[r] == endpoint]

    # ---- records name keys, never hosts -------------------------------------------------
    def _secrets(self) -> list[tuple[str, str]]:
        """(literal, placement key), longest literal first, so ``user@host:22`` is replaced
        before the bare ``host`` inside it."""
        pairs: dict[str, str] = {}
        for name, url in self.endpoints.items():
            if not url:
                continue
            key = f"<endpoint:{name}>"
            pairs[url] = key
            parts = urlsplit(url)
            for bit in (parts.netloc, parts.hostname, parts.path.strip("/")):
                if bit and len(bit) > 2 and bit != url:
                    pairs.setdefault(bit, key)
        for role, spec in self.reach.items():
            pub = str((spec or {}).get("publish", ""))
            if not pub:
                continue
            key = f"<reach:{role}>"
            pairs[pub] = key
            host = pub.rpartition(":")[0]
            if host:
                pairs.setdefault(host, key)
        if self.registry:
            pairs[self.registry] = "<registry>"
            host = self.registry.rpartition(":")[0]
            if host:
                pairs.setdefault(host, "<registry>")
        return sorted(pairs.items(), key=lambda kv: -len(kv[0]))

    def redact(self, text: str) -> str:
        for literal, key in self._secrets():
            if literal in text:
                text = re.sub(re.escape(literal), key, text)
        return text
