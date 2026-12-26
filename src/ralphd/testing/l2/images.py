"""Content-hashed images: ``<prefix>/l2/<role>:<hash>``.

The hash covers the assembled build context (files and executable bits: the role's Dockerfile,
the ralphd wheel, the controller and worker sources, anything else the role copies in) and the
base image's digest. The same inputs give the same tag on any host, and one changed byte gives a
new one. The hash is platform-free on purpose, so one tag can serve every architecture.

``ensure`` makes a role's image present on one endpoint:

1. the endpoint's daemon already has the tag: done (``local``);
2. a registry is configured and its manifest list for the tag has the endpoint's platform: pull
   it (``pulled``). A tag that exists for other platforms only is not enough, and an
   amd64-only tag would make an arm64 pull fail;
3. otherwise build it: for the union of the platforms the registry already serves, the
   endpoint's and the publish platforms, and push, when a registry is configured, or on the
   endpoint's own daemon when none is (``built``).

The publish platforms (``platforms=``, else ``RALPHD_L2_PLATFORMS``, comma-separated, such as
``linux/amd64,linux/arm64``) are what the registry must serve once ``ensure`` returns, besides the
endpoint's own: the CI Prepare stage builds on one agent for the shards of every architecture, so
a cold agent of either pulls a tag and none builds it. With them set, a tag the daemon has, or
one the registry serves for fewer platforms, is not enough: it is built for the union and pushed.
They need a registry (no other daemon can reach an image the endpoint built), so without one they
are refused rather than silently dropped. A stage that must not build pulls its own platform and
ignores them.

Images carry no attempt label: they are shared by attempts, and teardown never touches them.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .docker import Docker, DockerFactory
from .placement import Placement
from .records import Records

PKG = Path(__file__).resolve().parent
IMAGES = PKG / "images"
CONTROL = PKG / "control"
WHEEL_ENV = "RALPHD_L2_WHEEL"
# A stage that must not build (a CI shard or lane: the Prepare stage builds every image once)
# sets this: `ensure_role` then refuses to build and says which tag is missing.
NO_BUILD_ENV = "RALPHD_L2_NO_BUILD"
# The platforms a registry-backed ImageSet publishes every image for, besides the endpoint's own.
PLATFORMS_ENV = "RALPHD_L2_PLATFORMS"
# set, ImageSet builds without the registry layer cache
NO_CACHE_ENV = "RALPHD_L2_NO_CACHE"
# set, the images job's half and merge steps rebuild a heavy image the registry already serves
FORCE_ENV = "RALPHD_L2_FORCE"
# The CI lanes' own images, built from a directory of the checkout (its Dockerfile pins its
# base by digest): role -> directory. They are planned and ensured like any other role.
LANE_DIRS = {"lane-browser": "ci/browser", "lane-docker-tier": "ci/docker-tier"}
# The heavy part of the job image (container/Dockerfile up to its copy of the checkout, plus the
# runtime dependencies): the docker tier's modules build only the thin rest on top of it, on their
# own node (tests/docker_image_share.py, RALPHD_TEST_JOB_BASE), instead of the whole recipe each.
# Its tag hashes the recipe's head and the dependency pins, never the sources or the wheel.
JOB_BASE_ROLE = "job-base"
JOB_DOCKERFILE = "container/Dockerfile"

# Every base is pinned by its index digest, here, so a role's tag is the same on every node and a base
# that moves upstream changes no tag until someone moves the pin on purpose (nothing here follows a tag).
PY_BASE = "python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"
ALPINE_BASE = "alpine:3.21@sha256:bc21487101ae47172509130ee1092cc273a831968d64b617776d1f69c81e42ab"
CADDY_BASE = "caddy:2.11.9-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0"
# variant -> the base image its worker is built on. Together they cover Python 3.11 (the floor,
# ``pipuser``) up to 3.14 (the newest supported, ``uvtool``).
VARIANT_BASES = {
    "pipx": PY_BASE,
    "pipuser": "python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34",
    "uvtool": "python:3.14-slim@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604",
    "venv": "python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7",
    "jobimage": "python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64",
    "selfdev": "debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0",
}
VARIANTS = tuple(VARIANT_BASES)
# The job base's FROM (container/Dockerfile names a tag, never a digest) -> the index digest the job base is
# built on. Without the pin each node would hash the digest its own daemon last pulled for the tag, so the
# images job's halves and its Merge (and Prepare's check) would name different job-base tags. The same
# digest as the jobimage variant's base, so the two share their layers. Move it with that pin, on purpose.
JOB_BASE_FROM_PINS = {
    "python:3.12-slim-bookworm": VARIANT_BASES["jobimage"],
}
# A role that carries the ralphd wheel is two images. Its ``base-<role>`` is the heavy part (the OS
# packages, the dependencies, the account): built once natively per architecture by the images job,
# tagged by a hash of its Dockerfile, requirements and pinned base alone (never the wheel or a
# source), and published to the registry. The role itself is the thin top, ``FROM`` that base: the
# wheel installed without dependencies and a copy, built locally in seconds on whichever node needs
# it and never pushed. A role without a wheel (git, tlsproxy, the lane images) is its own heavy image.
_PROTO, _RALPHD = "requirements-proto.txt", "requirements-ralphd.txt"
_WORKER_TOP = ["l2control", "wheels"]
ROLES: dict[str, dict] = {
    "controller": {"base": PY_BASE, "copy": ["l2control"], "base_copy": [_PROTO]},
    "worker": {"base": PY_BASE, "copy": _WORKER_TOP, "base_copy": [_PROTO, _RALPHD]},
    "cli": {"base": PY_BASE, "copy": ["wheels", "l2client.py", "faultproxy.py"], "base_copy": [_RALPHD]},
    "git": {"base": ALPINE_BASE, "copy": []},
}
# install variants of the worker (PRD E.1), each built from the tree's wheel. Not part of the
# stack's roles: Stack.variant_worker ensures one when a test asks for it.
for _v, _base in VARIANT_BASES.items():
    ROLES[f"worker-{_v}"] = {"base": _base, "copy": _WORKER_TOP, "base_copy": [_PROTO, _RALPHD]}
for _r in [r for r, spec in ROLES.items() if "base_copy" in spec]:
    ROLES[f"base-{_r}"] = {"base": ROLES[_r]["base"], "copy": ROLES[_r].pop("base_copy")}
    ROLES[_r]["onbase"] = f"base-{_r}"
# the ralphd.dist tops: no base of their own, each reuses a stack role's base for its dependencies.
# Not part of the stack's roles.
for _r, _on in (("dist-controller", "base-controller"), ("dist-worker", "base-worker")):
    ROLES[_r] = {"base": PY_BASE, "copy": ["wheels"], "onbase": _on}
# the TLS-ending proxy of the distributed TLS scenario: heavy, like git. Not part of the stack's roles.
ROLES["tlsproxy"] = {"base": CADDY_BASE, "copy": ["tlsproxy.Caddyfile"]}
# the roles of the stack itself: planned and ensured with it. A variant is planned when asked for.
STACK_ROLES = ("controller", "worker", "cli", "git")
# the image each placement role runs
ROLE_IMAGE = {"controller": "controller", "cli": "cli", "git": "git",
              "worker-1": "worker", "worker-2": "worker",
              **{f"worker-{v}": f"worker-{v}" for v in VARIANTS}}
# CI's chosen dependency indexes (ci/deps_cache.py decides once per build): the pip index and the npm
# registry a Dockerfile's `ARG PIP_INDEX_URL` / `ARG NPM_REGISTRY` take. Empty or unset: the Dockerfile's own
# default, the public one. They reach a build as --build-arg only and are never an input of the tag hash.
DEPS_BUILD_ARGS = {"CI_DEPS_PIP_INDEX_URL": "PIP_INDEX_URL", "CI_DEPS_NPM_REGISTRY": "NPM_REGISTRY"}

ARCH = {"x86_64": "amd64", "aarch64": "arm64", "arm64": "arm64", "amd64": "amd64"}


def deps_build_args(ctx: str | Path, env: dict[str, str] | None = None) -> list[str]:
    """`--build-arg` pairs for the dependency indexes CI chose, for each one set and declared as an ARG by
    the Dockerfile in ``ctx`` (a recipe that installs nothing from that index takes no argument)."""
    env = os.environ if env is None else env
    try:
        recipe = (Path(ctx) / "Dockerfile").read_text()
    except OSError:
        return []
    declared = {line.split()[1].split("=", 1)[0] for line in recipe.splitlines()
                if line.upper().startswith("ARG ") and len(line.split()) > 1}
    out: list[str] = []
    for var, arg in DEPS_BUILD_ARGS.items():
        value = env.get(var, "").strip()
        if value and arg in declared:
            out += ["--build-arg", f"{arg}={value}"]
    return out


def tree_hash(ctx: str | Path, base: str) -> str:
    h = hashlib.sha256()
    h.update(f"base={base}\n".encode())
    for root, dirs, files in os.walk(ctx):
        dirs.sort()
        for name in sorted(files):
            p = os.path.join(root, name)
            h.update(f"{os.path.relpath(p, ctx)}\0{os.stat(p).st_mode & 0o111}\0".encode())
            h.update(_content_digest(p))
    return h.hexdigest()[:20]


def _content_digest(path: str) -> bytes:
    """A file's digest. A wheel is digested by its members' names and bytes: a rebuild of the
    same tree writes different zip timestamps, and that must not move the tag."""
    if path.endswith(".whl") and zipfile.is_zipfile(path):
        h = hashlib.sha256()
        with zipfile.ZipFile(path) as z:
            for name in sorted(z.namelist()):
                h.update(name.encode() + b"\0" + hashlib.sha256(z.read(name)).digest())
        return h.digest()
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).digest()


def _instructions(text: str) -> list[str]:
    """``text``'s Dockerfile instructions, each with its continuation lines joined in (comments
    and blank lines dropped)."""
    out: list[str] = []
    cur = ""
    for line in text.splitlines():
        if not cur and (not line.strip() or line.lstrip().startswith("#")):
            continue
        cur += line + "\n"
        if not line.rstrip().endswith("\\"):
            out.append(cur)
            cur = ""
    if cur:
        out.append(cur)
    return out


def _copies_context(step: str) -> bool:
    """Whether a Dockerfile instruction copies from the build context: a COPY or ADD that is not a
    ``COPY --from=<stage>`` (which copies out of another stage of the same recipe and needs no context)."""
    words = step.split()
    return bool(words) and words[0].upper() in ("COPY", "ADD") and not any(
        w.lower().startswith("--from=") for w in words[1:] if w.startswith("--"))


def _from_parts(step: str) -> tuple[str, str] | None:
    """A FROM instruction's (image, stage alias), the alias lower-cased and "" when there is none; None
    for any other instruction."""
    words = [w for w in step.split() if not w.startswith("--")]
    if not words or words[0].upper() != "FROM" or len(words) < 2:
        return None
    alias = words[3].lower() if len(words) >= 4 and words[2].upper() == "AS" else ""
    return words[1], alias


def split_job_recipe(text: str) -> tuple[str, str]:
    """``container/Dockerfile`` split at its copy of the checkout: (head, tail). The head (FROM,
    system packages, node, the agents and their npm-packages stage, the browser) needs no build
    context (a ``COPY --from`` of its own stage is not a copy of the checkout); the tail is what a
    source change rebuilds.

    Two shapes split. When the first copy of the checkout is in a stage built FROM the head's last
    stage (``FROM runtime AS pip-packages`` after ``FROM system AS runtime``), the tail is that
    stage and everything after it, and ``job_tail_recipe`` builds it with the head image standing in
    for that last stage. Otherwise the tail starts at the copy itself (the copy, the ralphd install
    and everything after), and ``FROM <head image>`` plus the tail builds the same image the whole
    recipe does."""
    steps = _instructions(text)
    at = next((i for i, st in enumerate(steps) if _copies_context(st)), None)
    if at is None:
        raise ValueError(f"{JOB_DOCKERFILE} has no COPY of the checkout to split the recipe at")
    if not steps or _from_parts(steps[0]) is None:
        raise ValueError(f"{JOB_DOCKERFILE} does not start with FROM")
    froms = [i for i in range(at + 1) if _from_parts(steps[i]) is not None]
    stage = froms[-1]
    if stage > 0:
        image = _from_parts(steps[stage])[0].lower()
        earlier = {_from_parts(steps[i])[1] for i in froms[:-1]} - {""}
        if image in earlier:
            if image != _from_parts(steps[froms[-2]])[1]:
                raise ValueError(f"{JOB_DOCKERFILE}'s copy of the checkout is in a stage built FROM {image}, "
                                 f"which is not the last stage before it: the head image would not stand in for it")
            return "".join(steps[:stage]), "".join(steps[stage:])
    return "".join(steps[:at]), "".join(steps[at:])


def job_tail_recipe(text: str, base: str) -> str:
    """The Dockerfile that builds ``text``'s tail (``split_job_recipe``) on the image ``base`` built
    from its head (the job base): the same image the whole recipe builds."""
    head, tail = split_job_recipe(text)
    if _from_parts(_instructions(tail)[0]) is None:
        return f"FROM {base}\n{tail}"
    last = [p for p in map(_from_parts, _instructions(head)) if p is not None][-1]
    return f"FROM {base} AS {last[1]}\n{tail}"


def job_base_recipe(text: str, dependencies: list[str]) -> str:
    """The job base's Dockerfile: the recipe's head, then the ralphd runtime ``dependencies``
    (pyproject) and every pinned ``pip install`` of the tail, so the tail's own installs find them
    satisfied and only ralphd itself is installed per build.

    A tail that is stages of its own (``split_job_recipe``) installs into a prefix in a stage that
    alone declares the pip index ARG: the base keeps that stage, with the ARGs it declares, its copy
    of the checkout dropped and the checkout in its ``pip install`` replaced by the dependency list,
    and then a final stage on the head that copies the stage's prefix in (the tail's own
    ``COPY --from`` lines). So the base installs from the index CI chose, and no index URL reaches
    its config. Otherwise the base is the head, the dependency install, and every pinned
    ``pip install`` of the tail that installs no checkout (with the ARGs it reads)."""
    head, tail = split_job_recipe(text)
    reqs = "".join(f"{d}\n" for d in dependencies)
    copy_reqs = "COPY requirements-job.txt /tmp/requirements-job.txt\n"
    steps = _instructions(tail)
    if _from_parts(steps[0]) is not None:
        stages: list[list[str]] = []
        for st in steps:
            if _from_parts(st) is not None:
                stages.append([])
            stages[-1].append(st)
        alias = _from_parts(stages[0][0])[0]
        names = {_from_parts(s[0])[1] for s in stages[:-1]} - {""}
        installs = []
        for st in stages[0][1:]:
            if st.upper().startswith("RUN PIP INSTALL"):
                installs.append(re.sub(r"(?<=\s)/opt/ralphd(?=\s)",
                                       "-r /tmp/requirements-job.txt" if reqs else "", st))
        pip_stage = (stages[0][0] + "".join(st for st in stages[0][1:] if st.split(None, 1)[0].upper() == "ARG")
                     + (copy_reqs if reqs else "") + "".join(installs))
        copies = [st for st in stages[-1][1:] if st.split(None, 1)[0].upper() == "COPY"
                  and any(w.lower().startswith("--from=") and w.split("=", 1)[1].lower() in names
                          for w in st.split()[1:])]
        return head + pip_stage + f"FROM {alias}\n" + "".join(copies)
    pins = [st for st in steps
            if st.split(None, 1)[0].upper() == "ARG"
            or (st.upper().startswith("RUN PIP INSTALL") and "/opt/ralphd" not in st)]
    return (head + copy_reqs + "RUN pip install --no-cache-dir -r /tmp/requirements-job.txt\n"
            + "".join(pins)) if reqs else head + "".join(pins)


def assemble(role: str, out_dir: str | Path, *, wheel: str | Path | None) -> Path:
    """The build context for ``role`` in ``out_dir/role`` (recreated)."""
    ctx = Path(out_dir) / role
    if ctx.exists():
        shutil.rmtree(ctx)
    ctx.mkdir(parents=True)
    dockerfile = f"{role[5:]}.base.Dockerfile" if role.startswith("base-") else f"{role}.Dockerfile"
    shutil.copy(IMAGES / dockerfile, ctx / "Dockerfile")
    for item in ROLES[role]["copy"]:
        dst = ctx / item
        if item == "l2control":
            shutil.copytree(CONTROL, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        elif item == "wheels":
            if wheel is None:
                raise ValueError(f"image {role} needs the ralphd wheel: pass wheel= or set "
                                 f"{WHEEL_ENV}")
            dst.mkdir()
            shutil.copy(wheel, dst)
        elif item == "faultproxy.py":
            shutil.copy(PKG / item, dst)
        else:
            shutil.copy(IMAGES / item, dst)
    return ctx


def build_wheel(out_dir: str | Path, repo: str | Path | None = None) -> Path:
    """Build the tree's wheel into ``out_dir`` with the running interpreter."""
    repo = Path(repo) if repo else PKG.parents[3]
    if not (repo / "pyproject.toml").is_file():
        raise ValueError(f"no checkout at {repo} to build a wheel from: pass wheel= or set "
                         f"{WHEEL_ENV}")
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation",
                    "-q", "-w", str(out), str(repo)], check=True, capture_output=True, timeout=600)
    return sorted(out.glob("ralphd-*.whl"))[-1]


def base_digest(d: Docker, ref: str) -> str:
    """The base image's repo digest (its manifest-list digest for a multi-platform tag). The
    daemon's own copy decides; a missing base is pulled once."""
    def digests() -> list[str]:
        r = d.run("image", "inspect", "--format", "{{json .RepoDigests}}", ref, check=False)
        return json.loads(r.stdout or "null") or [] if r.returncode == 0 else []
    found = digests()
    if not found:
        d.run("pull", "-q", ref)
        found = digests()
    if not found:
        return d.out("image", "inspect", "--format", "{{.Id}}", ref)
    return sorted(found)[0].partition("@")[2]


def endpoint_platform(d: Docker) -> str:
    os_, arch = d.out("info", "--format", "{{.OSType}} {{.Architecture}}").split()
    return f"{os_}/{ARCH.get(arch, arch)}"


def manifest_platforms(d: Docker, ref: str) -> set[str] | None:
    """The platforms the registry serves for ``ref``, or None when the tag is absent."""
    found = platform_digests(d, ref)
    return None if found is None else set(found)


def platform_digests(d: Docker, ref: str) -> dict[str, str] | None:
    """platform -> manifest digest of what the registry serves for ``ref``, a manifest list or one
    image manifest, or None when the tag is absent."""
    r = d.run("buildx", "imagetools", "inspect", "--raw", ref, check=False)
    if r.returncode != 0 and "not found" in (r.stderr or "").lower():
        return None                     # the registry answered: no such tag (no second round trip)
    if r.returncode != 0:
        r = d.run("manifest", "inspect", ref, check=False)
        if r.returncode != 0:
            return None
    try:
        doc = json.loads(r.stdout)
    except ValueError:
        return None
    if "manifests" not in doc and "config" in doc:
        return _image_platform(d, ref)
    return {f"{m['platform']['os']}/{m['platform']['architecture']}": m.get("digest", "")
            for m in doc.get("manifests", []) if m.get("platform", {}).get("os") not in (None,
                                                                                         "unknown")}


def _image_platform(d: Docker, ref: str) -> dict[str, str]:
    """The platform of a tag that is one image manifest and no list: a single-platform push without
    provenance makes one, and only the image's config names its platform. Empty when unreadable."""
    r = d.run("buildx", "imagetools", "inspect", "--format", "{{json .}}", ref, check=False)
    if r.returncode != 0:
        return {}
    try:
        doc = json.loads(r.stdout)
        return {f"{doc['image']['os']}/{doc['image']['architecture']}": doc["manifest"]["digest"]}
    except (ValueError, KeyError, TypeError):
        return {}


def publish_platforms(value: str | None) -> frozenset[str]:
    """``linux/amd64,linux/arm64`` -> the set of those platforms; empty or unset -> none. A
    member that is not ``<os>/<arch>`` is refused (a typo must not publish fewer platforms)."""
    out = set()
    for item in (value or "").split(","):
        item = item.strip()
        if not item:
            continue
        os_, _, arch = item.partition("/")
        if not os_ or not arch or "/" in arch:
            raise ValueError(f"{PLATFORMS_ENV}: {item!r} is not an <os>/<arch> platform")
        out.add(f"{os_}/{ARCH.get(arch, arch)}")
    return frozenset(out)


def is_heavy(role: str) -> bool:
    """Whether ``role`` is published to the registry by the images job: a base, git or a lane image.
    The thin tops are built locally from them."""
    return not ROLES.get(role, {}).get("onbase")


@dataclass
class Planned:
    role: str
    ctx: Path
    base: str
    hash: str


class ImageSet:
    def __init__(self, placement: Placement, planned: dict[str, Planned], *,
                 docker: DockerFactory | None = None, records: Records | None = None,
                 platforms: frozenset[str] | set[str] | None = None):
        self.placement = placement
        self.planned = planned
        self.platforms = frozenset(publish_platforms(os.environ.get(PLATFORMS_ENV))
                                   if platforms is None else platforms)
        if self.platforms and not placement.registry:
            raise ValueError(f"publish platforms {sorted(self.platforms)} need a registry: "
                             f"without one an image lives on the daemon that built it")
        self.records = records or Records(placement.redact)
        self._docker = docker or self._default_docker
        self._wheel: Path | None = None
        self._work: Path | None = None
        self._pinned: dict[str, dict[str, str]] = {}

    # ---- planning -----------------------------------------------------------------------
    @classmethod
    def plan(cls, placement: Placement, *, wheel: str | Path | None = None,
             work_dir: str | Path | None = None, docker: DockerFactory | None = None,
             records: Records | None = None, roles: list[str] | None = None,
             platforms: frozenset[str] | set[str] | None = None,
             pinned: dict[str, dict[str, str]] | None = None) -> ImageSet:
        """``pinned`` (role -> {"base", "hash"}, what ``plan_record`` returned on another node)
        fixes each role's base image and demands the same tag: the halves of a split build, planned
        on nodes that pulled their bases at different times, must agree on every tag."""
        records = records or Records(placement.redact)
        self = cls(placement, {}, docker=docker, records=records, platforms=platforms)
        self._pinned = pinned or {}
        work = Path(work_dir) if work_dir else Path(tempfile.mkdtemp(prefix="ralphd-l2-ctx-"))
        wheel = wheel or os.environ.get(WHEEL_ENV) or None
        if wheel is None and any("wheels" in ROLES[r]["copy"] for r in (roles or STACK_ROLES)):
            wheel = build_wheel(work / "wheel")
        self._wheel, self._work = wheel, work
        for role in roles or STACK_ROLES:
            if role not in self.planned:
                self._plan_role(role)
        records.emit("images.plan", tags={r: p.hash for r, p in self.planned.items()})
        return self

    def _plan_role(self, role: str) -> Planned:
        ctx = assemble(role, self._work / "ctx", wheel=self._wheel)
        pin = self._pinned.get(role)
        if ROLES[role].get("onbase"):
            # the thin top builds FROM its heavy base, named by the tag its content hash makes
            base = self.ref(self.plan_role(ROLES[role]["onbase"]).role)
        elif pin:
            base = pin["base"]
        elif "@" in ROLES[role]["base"]:
            base = ROLES[role]["base"]
        else:
            probe = self._docker(self.placement.endpoint_of("controller"),
                                 self.placement.endpoint_name("controller"))
            base = f"{ROLES[role]['base']}@{base_digest(probe, ROLES[role]['base'])}"
        self.planned[role] = Planned(role, ctx, base, tree_hash(ctx, base))
        self._check_pin(role)
        return self.planned[role]

    def _check_pin(self, role: str) -> None:
        pin = self._pinned.get(role)
        if pin and pin.get("hash") != self.planned[role].hash:
            raise RuntimeError(f"image {role}: this node plans tag {self.planned[role].hash} from the "
                               f"pinned base {pin['base']}, the plan says {pin.get('hash')}: the build "
                               f"context differs between the nodes of a split build")

    def plan_record(self) -> dict[str, dict[str, str]]:
        """role -> {"base": ref@digest, "hash"}: what another node pins to plan the same tags."""
        return {r: {"base": p.base, "hash": p.hash} for r, p in self.planned.items() if is_heavy(r)}

    def plan_lane(self, role: str, repo: str | Path) -> Planned:
        """Plan one CI lane image (a ``LANE_DIRS`` role) from its directory of ``repo``. The
        directory is the whole build context and its Dockerfile's FROM line the base."""
        src = Path(repo) / LANE_DIRS[role]
        dockerfile = src / "Dockerfile"
        if not dockerfile.is_file():
            raise ValueError(f"no {dockerfile} to build the {role} image from")
        base = next((ln.split()[1] for ln in dockerfile.read_text().splitlines()
                     if ln.upper().startswith("FROM ")), "")
        if not base:
            raise ValueError(f"{dockerfile} has no FROM line")
        work = self._work or Path(tempfile.mkdtemp(prefix="ralphd-l2-ctx-"))
        ctx = work / "ctx" / role
        if ctx.exists():
            shutil.rmtree(ctx)
        shutil.copytree(src, ctx, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        self.planned[role] = Planned(role, ctx, base, tree_hash(ctx, base))
        self._check_pin(role)
        self.records.emit("images.plan", tags={role: self.planned[role].hash})
        return self.planned[role]

    def plan_job_base(self, repo: str | Path) -> Planned:
        """Plan the job base (``JOB_BASE_ROLE``) from ``repo``'s ``container/Dockerfile`` and the
        ``[project] dependencies`` of its ``pyproject.toml``. The context holds only the derived
        recipe and the dependency list; the base is the recipe's FROM image at the digest
        JOB_BASE_FROM_PINS gives it (or the plan's, on a node given one; a build with no registry may
        resolve an unpinned FROM through its own daemon). A heavy role: the images job publishes it per architecture."""
        import tomllib
        src = Path(repo)
        dockerfile = src / JOB_DOCKERFILE
        if not dockerfile.is_file():
            raise ValueError(f"no {dockerfile} to build the {JOB_BASE_ROLE} image from")
        deps = tomllib.loads((src / "pyproject.toml").read_text())["project"].get(
            "dependencies", [])
        recipe = job_base_recipe(dockerfile.read_text(), deps)
        base = recipe.split(None, 2)[1]
        pin = self._pinned.get(JOB_BASE_ROLE)
        if pin:
            # a split build's other nodes take the digest the planning node resolved
            base = pin["base"]
        elif "@" not in base and base in JOB_BASE_FROM_PINS:
            base = JOB_BASE_FROM_PINS[base]
        elif "@" not in base and self.placement.registry:
            # published images must hash the same on every node: a tag resolved by this daemon would not
            raise ValueError(f"{JOB_DOCKERFILE} builds FROM {base}, which JOB_BASE_FROM_PINS does not pin: "
                             f"pin its index digest there before the images job publishes {JOB_BASE_ROLE}")
        elif "@" not in base:
            probe = self._docker(self.placement.endpoint_of("controller"),
                                 self.placement.endpoint_name("controller"))
            base = f"{base}@{base_digest(probe, base)}"
        work = self._work or Path(tempfile.mkdtemp(prefix="ralphd-l2-ctx-"))
        ctx = work / "ctx" / JOB_BASE_ROLE
        if ctx.exists():
            shutil.rmtree(ctx)
        ctx.mkdir(parents=True)
        (ctx / "Dockerfile").write_text(recipe)
        (ctx / "requirements-job.txt").write_text("".join(f"{d}\n" for d in deps))
        self.planned[JOB_BASE_ROLE] = Planned(JOB_BASE_ROLE, ctx, base, tree_hash(ctx, base))
        self._check_pin(JOB_BASE_ROLE)
        self.records.emit("images.plan", tags={JOB_BASE_ROLE: self.planned[JOB_BASE_ROLE].hash})
        return self.planned[JOB_BASE_ROLE]

    def plan_role(self, role: str) -> Planned:
        """Plan one more role (an install variant) from the wheel and work directory this set
        was planned with."""
        if role not in self.planned:
            self._plan_role(role)
            self.records.emit("images.plan", tags={role: self.planned[role].hash})
        return self.planned[role]

    def _default_docker(self, endpoint: str, key: str) -> Docker:
        return Docker(endpoint, key=key, redact=self.placement.redact, emit=self.records.emit)

    # ---- tags ---------------------------------------------------------------------------
    def tag(self, role: str) -> str:
        return f"l2/{role}:{self.planned[role].hash}"

    def ref(self, role: str) -> str:
        """The reference every endpoint uses: registry-qualified when one is configured."""
        reg = self.placement.registry
        return f"{reg}/{self.tag(role)}" if reg else f"ralphd-{self.tag(role).replace('/', '-', 1)}"

    def refs(self) -> dict[str, str]:
        return {r: self.ref(r) for r in self.planned}

    # ---- ensure -------------------------------------------------------------------------
    def ensure(self, endpoints: list[str] | None = None) -> list[dict]:
        """Make every planned image the endpoint's roles need present on each endpoint (all the
        placement's endpoints by default). Returns one record per (endpoint, role)."""
        out = []
        for ep in endpoints or self.placement.used_endpoints():
            d = self._docker(self.placement.endpoints[ep], ep)
            need = sorted({ROLE_IMAGE[r] for r in self.placement.roles_on(ep)} & set(self.planned))
            for role in need:
                out.append(self.ensure_role(d, role))
        return out

    def ensure_role(self, d: Docker, role: str, *, builder: Callable[[], Docker] | None = None,
                    no_build: bool = False) -> dict:
        """``no_build`` is what ``RALPHD_L2_NO_BUILD=1`` does, for this call (and its base's)."""
        item, ref = self.planned[role], self.ref(role)
        t0 = time.monotonic()
        rec = {"role": role, "endpoint": f"endpoint:{d.key}", "tag": self.tag(role)}

        def done(path: str, **more) -> dict:
            r = {**rec, "path": path, "s": round(time.monotonic() - t0, 3), **more}
            self.records.emit("images.ensure", **r)
            return r

        if not is_heavy(role):
            return self._ensure_top(d, role, done, builder, no_build)
        no_build = no_build or bool(os.environ.get(NO_BUILD_ENV))
        publish = set() if no_build else set(self.platforms)
        local = d.ok("image", "inspect", ref)
        if local and not publish:
            return done("local")
        want = endpoint_platform(d)
        reg = self.placement.registry
        if no_build:
            # a stage that must not build may still pull what the Prepare stage pushed. The daemon
            # pulls (its host's resolver names the registry); a client-side manifest inspect from a
            # lane container, which has no host network, may not even resolve it. A multi-platform
            # tag without this daemon's platform fails the pull too.
            if reg and d.run("pull", "-q", "--platform", want, ref, check=False).returncode == 0:
                return done("pulled", platforms=[want])
            raise RuntimeError(f"image {self.tag(role)} is not on endpoint {d.key} and "
                               f"{NO_BUILD_ENV} is set: the images job (build-dev-images) builds "
                               f"every base image, a build, shard or lane never does")
        if not reg:
            d.run("build", "-q", "--platform", want, "--build-arg", f"BASE={item.base}",
                  *deps_build_args(item.ctx), "-t", ref, str(item.ctx), timeout=3600)
            return done("built", platforms=want)
        have = manifest_platforms(d, ref)
        need = publish | {want}
        if have is not None and need <= have:
            if local:
                return done("local", platforms=sorted(have))
            d.run("pull", "-q", ref)
            return done("pulled", platforms=sorted(have))
        if need - {want}:
            raise RuntimeError(f"image {self.tag(role)} is not served for {sorted(need - {want})}: "
                               f"another architecture is built natively on a node of its own "
                               f"(the images job: ensure_half, merge_role), never emulated here")
        more = {}
        if have:
            # the tag serves other platforms only: build this one natively as a half and merge it in,
            # so what the tag serves is never rebuilt (and never emulated)
            self.ensure_half(d, role, want)
            self.merge_role(d, role, platforms=have | need)
            more = {"widened_from": sorted(have)}
            platforms = sorted(have | need)
        else:
            platforms = sorted(need)
            self._buildx_push(builder() if builder else d, role, platforms, ref)
        if not d.ok("image", "inspect", ref):
            d.run("pull", "-q", ref)
        return done("built", platforms=platforms, **more)

    def _ensure_top(self, d: Docker, role: str, done: Callable[..., dict],
                    builder: Callable[[], Docker] | None, no_build: bool) -> dict:
        """A thin top: built on this daemon from its heavy base (pulled from the registry, or built
        and kept here without one), natively, in seconds. Never pushed."""
        item, ref = self.planned[role], self.ref(role)
        if d.ok("image", "inspect", ref):
            return done("local")
        self.ensure_role(d, ROLES[role]["onbase"], builder=builder, no_build=no_build)
        want = endpoint_platform(d)
        d.run("build", "-q", "--platform", want, "--build-arg", f"BASE={item.base}",
              *deps_build_args(item.ctx), "-t", ref, str(item.ctx), timeout=3600)
        return done("built", platforms=want)

    def missing(self, d: Docker, platforms: frozenset[str] | set[str] = frozenset()) -> list[str]:
        """The planned heavy roles whose registry tag does not serve this daemon's platform and
        ``platforms``: what the images job has to build (a build with no registry keeps its own)."""
        if not self.placement.registry:
            return []
        need = set(platforms) | {endpoint_platform(d)}
        heavy = [r for r in self.planned if is_heavy(r)]
        # one registry round trip per role, in parallel: Check and Prepare ask for every heavy role
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=max(1, min(8, len(heavy)))) as pool:
            served = dict(zip(heavy, pool.map(lambda r: manifest_platforms(d, self.ref(r)), heavy)))
        return sorted(r for r in heavy if not need <= (served[r] or set()))

    # ---- native halves ------------------------------------------------------------------
    # A build for several architectures, split: each architecture is built natively on its own
    # node (``ensure_half``, no emulation) and pushed under ``<ref>-<arch>``; ``merge_role`` then
    # makes the one multi-platform ``<ref>`` out of the halves.
    def half_ref(self, role: str, platform: str) -> str:
        return f"{self.ref(role)}-{platform.partition('/')[2]}"

    def _cache_ref(self, role: str, platform: str) -> str:
        return f"{self.placement.registry}/l2/cache-{role}-{platform.partition('/')[2]}"

    def _buildx_push(self, b: Docker, role: str, platforms: list[str], target: str) -> None:
        """buildx build + push of ``platforms`` to ``target`` with a per-role, per-architecture
        registry layer cache, so a commit that changes only the wheel rebuilds the wheel's layers.
        The cache is best effort: a build that fails with it is run again without."""
        item = self.planned[role]
        deps = deps_build_args(item.ctx)
        # a provenance attestation records the build arguments: a published image built through a site's
        # cache carries none, so it never names the cache. A registry may serve OCI media types alone and
        # refuse Docker's ("manifest invalid"), which a single-platform push without provenance sends
        # unless it asks for OCI
        base = ["buildx", "build", "-q", "--platform", ",".join(platforms),
                "--build-arg", f"BASE={item.base}", *deps, *(["--provenance=false"] if deps else []),
                "-t", target, "--push", "--output", "type=image,oci-mediatypes=true"]
        if self.placement.registry and not os.environ.get(NO_CACHE_ENV):
            caches = [self._cache_ref(role, p) for p in platforms]
            cached = base + [a for c in caches[:1] for a in ("--cache-from", f"type=registry,ref={c}")]
            cached += ["--cache-to", f"type=registry,ref={caches[0]},mode=max,ignore-error=true"]
            if len(platforms) == 1:
                r = b.run(*cached, str(item.ctx), check=False, timeout=3600)
                if r.returncode == 0:
                    return
                self.records.emit("images.cache_failed", role=role, platform=platforms[0])
        b.run(*base, str(item.ctx), timeout=3600)

    def ensure_half(self, d: Docker, role: str, platform: str) -> dict:
        """Build ``role`` natively for ``platform`` (this daemon's own) and push its half. Nothing
        is built when the final tag already serves the platform or the half is already pushed."""
        if not is_heavy(role):
            raise ValueError(f"{role} is a thin top, built on the node that needs it: only a base is a half")
        if endpoint_platform(d) != platform:
            raise RuntimeError(f"{platform} is built natively: endpoint {d.key} is "
                               f"{endpoint_platform(d)}")
        if not self.placement.registry:
            raise ValueError("a half build pushes to a registry")
        t0 = time.monotonic()
        rec = {"role": role, "endpoint": f"endpoint:{d.key}", "tag": self.tag(role),
               "half": platform}

        def done(path: str) -> dict:
            r = {**rec, "path": path, "s": round(time.monotonic() - t0, 3)}
            self.records.emit("images.ensure", **r)
            return r

        force = bool(os.environ.get(FORCE_ENV))
        if not force and platform in (manifest_platforms(d, self.ref(role)) or set()):
            return done("registry")
        half = self.half_ref(role, platform)
        if not force and platform in (manifest_platforms(d, half) or set()):
            return done("half-registry")
        self._buildx_push(d, role, [platform], half)
        return done("built")

    def merge_role(self, d: Docker, role: str, platforms: set[str] | None = None) -> dict:
        """Make ``<ref>`` serve every publish platform (``platforms``, else the set's) out of the
        halves (no layer moves)."""
        t0 = time.monotonic()
        ref = self.ref(role)
        need = set(self.platforms if platforms is None else platforms)
        rec = {"role": role, "endpoint": f"endpoint:{d.key}", "tag": self.tag(role)}
        force = bool(os.environ.get(FORCE_ENV))
        have = manifest_platforms(d, ref)
        if not force and have is not None and need <= have:
            path = "registry"
        else:
            existing = {} if force else (platform_digests(d, ref) or {})
            sources = []
            for p in sorted(need):
                if p in (manifest_platforms(d, self.half_ref(role, p)) or set()):
                    sources.append(self.half_ref(role, p))
                elif existing.get(p):
                    # the tag already serves it (an earlier amd64-only build): keep that manifest
                    sources.append(f"{ref.rpartition(':')[0]}@{existing[p]}")
                else:
                    raise RuntimeError(f"no {p} half for {ref}: build it before merging")
            d.run("buildx", "imagetools", "create", "-t", ref, *sources, timeout=600)
            path = "merged"
        r = {**rec, "path": path, "platforms": sorted(need), "s": round(time.monotonic() - t0, 3)}
        self.records.emit("images.ensure", **r)
        return r
