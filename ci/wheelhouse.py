#!/usr/bin/env python3
"""The CI wheelhouse (PRD E.6): every dependency of the gate's venvs as a wheel, built once
per dependency-lock hash and architecture, so a shard stage or a lane creates its venv with
no network.

    ci/wheelhouse.py key                          # the dependency-lock hash
    ci/wheelhouse.py name                         # <lock hash>-<architecture>, the directory's name
    ci/wheelhouse.py build --root DIR             # build it under DIR (no-op when complete)
    ci/wheelhouse.py install --wheelhouse DIR --venv DIR [--only NAME ...] [--no-project]

The lock is the set of requirement strings the venvs install: pyproject.toml's dependencies,
its `dev` extra, its build-system requires, and CI_EXTRAS (what the gate adds: coverage, mutmut). There
is no lock file in the repository, so the lock hash is the hash of that sorted set plus the
interpreter's major.minor. A change to the version field or to anything outside those lists
leaves the hash alone, a changed requirement gives a new one. The architecture is the second
part of the directory's name: the wheels are built for the machine that ran `build`.

`build` is the only step that reaches an index. It writes into a temporary directory next to
the target and renames it, so a half-built wheelhouse is never seen, and drops a `.complete`
marker last. `install` runs `pip install --no-index` against the directory, then installs the
project itself editable with `--no-deps --no-index --no-build-isolation`. Nothing in it can
fall back to the network, and `--no-index` is the first thing the guard
(tests/unit/test_jenkinsfile_guard.py) looks for.

Stdlib only (it runs in a bare python image and in the lane images).
"""
from __future__ import annotations

import argparse
import hashlib
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Sequence
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
# What the gate's venvs install beyond pyproject: the coverage plugin the shards run with
# (pytest-cov brings coverage), what an editable install of the build backend needs, and the
# mutation tool of ci/mutation.py (PRD Decision 2), pinned: its mutant names are the ids that a
# before and an after run are paired by.
CI_EXTRAS = ("coverage>=7.4", "pytest-cov>=5", "editables", "mutmut==3.8.1")
COMPLETE = ".complete"

_ARCH = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


def requirements(root: Path) -> list[str]:
    """The lock: the requirement strings the gate's venvs install, sorted and de-duplicated."""
    doc = tomllib.loads((Path(root) / "pyproject.toml").read_text())
    project = doc.get("project", {})
    reqs = list(project.get("dependencies", []))
    for extra in ("dev",):
        reqs += project.get("optional-dependencies", {}).get(extra, [])
    reqs += doc.get("build-system", {}).get("requires", [])
    reqs += CI_EXTRAS
    return sorted({r.strip() for r in reqs if r.strip()})


def python_tag(version: Sequence[int] | None = None) -> str:
    v = version or sys.version_info
    return f"{v[0]}.{v[1]}"


def lock_hash(root: Path, python: str | None = None) -> str:
    """The dependency-lock hash: 16 hex digits of the sorted requirement set and the
    interpreter's major.minor. Equal inputs give an equal hash on any host."""
    h = hashlib.sha256()
    h.update(f"python={python or python_tag()}\n".encode())
    for r in requirements(root):
        h.update(r.encode() + b"\n")
    return h.hexdigest()[:16]


def architecture(machine: str | None = None) -> str:
    m = (machine or platform.machine()).lower()
    return _ARCH.get(m, m)


def name(root: Path, *, python: str | None = None, machine: str | None = None) -> str:
    return f"{lock_hash(root, python)}-{architecture(machine)}"


def is_complete(path: Path) -> bool:
    """Whether ``path`` holds the `.complete` marker. A marker this user may not read is not
    "missing": it exits with one message naming the marker and the uid (never a traceback, and
    never the misleading "not a complete wheelhouse"), because the cure is the tree's modes."""
    marker = Path(path) / COMPLETE
    try:
        return stat.S_ISREG(os.stat(marker).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except PermissionError:
        raise SystemExit(
            f"ci/wheelhouse.py: cannot read the wheelhouse marker {marker}: permission denied "
            f"for uid {os.getuid()} (a wheelhouse tree must be readable by every user, "
            "docs/ci.md 'The wheelhouse')") from None


def _run(argv: list[str], **kw) -> None:
    print("+ " + " ".join(argv), file=sys.stderr, flush=True)
    subprocess.run(argv, check=True, **kw)


def build(root: Path, out_root: Path, *, pip_args: Sequence[str] = (),
          reqs: Sequence[str] | None = None, target: str | None = None) -> Path:
    """Build the wheelhouse under ``out_root`` and return its directory. A complete one is
    reused. ``pip_args`` go to `pip wheel` (the tests point it at a local directory with
    --no-index --find-links; the CI build uses the default index)."""
    out_root = Path(out_root)
    target = target or name(root)
    final = out_root / target
    if is_complete(final):
        print(f"wheelhouse {target}: already built", file=sys.stderr)
        return final
    out_root.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f".{target}.", dir=out_root))
    try:
        reqs = list(requirements(root) if reqs is None else reqs)
        listing = tmp / "requirements.txt"
        listing.write_text("\n".join(reqs) + "\n")
        _run([sys.executable, "-m", "pip", "wheel", "--quiet", "--wheel-dir", str(tmp),
              "--requirement", str(listing), *pip_args])
        (tmp / COMPLETE).write_text(target + "\n")
        readable(tmp)
        if final.exists():
            shutil.rmtree(final)
        os.replace(tmp, final)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
    return final


def readable(directory: Path) -> None:
    """Let every user read ``directory`` and its files and enter its directories (mkdtemp makes it
    0700). The lane that installs from a wheelhouse runs as uid 1000 (ci/jenkins-lane-entry.sh),
    which on some agents is not the agent's user that built it."""
    directory = Path(directory)
    for path in [directory, *directory.rglob("*")]:
        if path.is_symlink():
            continue
        extra = 0o555 if path.is_dir() else 0o444
        path.chmod(path.stat().st_mode | extra)


def _req_name(req: str) -> str:
    return re.split(r"[<>=!~\[; ]", req, maxsplit=1)[0].strip().lower().replace("_", "-")


def install(wheelhouse: Path, venv: Path, *, root: Path | None = None,
            reqs: Sequence[str] | None = None, only: Sequence[str] = (),
            project: bool = True) -> None:
    """Create ``venv`` and install from ``wheelhouse`` alone: `--no-index`, so an index is never
    asked, and the project itself editable from ``root`` when ``project``."""
    wheelhouse, venv = Path(wheelhouse), Path(venv)
    if not is_complete(wheelhouse):
        raise SystemExit(f"{wheelhouse} is not a complete wheelhouse (no {COMPLETE})")
    reqs = list(requirements(root or REPO) if reqs is None else reqs)
    if only:
        keep = {n.lower().replace("_", "-") for n in only}
        reqs = [r for r in reqs if _req_name(r) in keep]
    shutil.rmtree(venv, ignore_errors=True)
    _run([sys.executable, "-m", "venv", str(venv)])
    py = str(venv / "bin" / "python")
    offline = ["--no-index", "--find-links", str(wheelhouse), "--quiet"]
    _run([py, "-m", "pip", "install", *offline, *reqs])
    if project:
        _run([py, "-m", "pip", "install", *offline, "--no-deps", "--no-build-isolation",
              "--editable", str(root or REPO)])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ci/wheelhouse.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for cmd in ("key", "name"):
        p = sub.add_parser(cmd)
        p.add_argument("--root", default=str(REPO))
    p = sub.add_parser("build")
    p.add_argument("--root", default=str(REPO))
    p.add_argument("--out", required=True, help="the directory wheelhouses live under")
    p.add_argument("--index-url", default="",
                   help="the pip index to build from (the site's dependency cache, ci/deps_cache.py); "
                        "empty: pip's default, the public index. Never part of the lock hash or the name")
    p = sub.add_parser("install")
    p.add_argument("--root", default=str(REPO))
    p.add_argument("--wheelhouse", required=True)
    p.add_argument("--venv", required=True)
    p.add_argument("--only", action="append", default=[])
    p.add_argument("--no-project", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "key":
        print(lock_hash(Path(a.root)))
    elif a.cmd == "name":
        print(name(Path(a.root)))
    elif a.cmd == "build":
        pip_args = ["--index-url", a.index_url] if a.index_url else []
        print(build(Path(a.root), Path(a.out), pip_args=pip_args))
    else:
        install(Path(a.wheelhouse), Path(a.venv), root=Path(a.root), only=a.only,
                project=not a.no_project)
    return 0


if __name__ == "__main__":
    sys.exit(main())
