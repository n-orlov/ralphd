#!/usr/bin/env python3
"""The risky-path rule (docs/ci.md "The risky-path rule"): does a diff against main touch a path
the gate alone does not vouch for? `ci/risky-paths` is the table of globs.

    ci/risky_paths.py                    # the working tree's branch against main
    ci/risky_paths.py --base <ref>       # against another base (the merge base is used)
    ci/risky_paths.py --paths-file <f>   # changed paths from a file, one per line ("-" is stdin)

It prints one `risky: <path> matches <glob>` line per risky path and then either
`full matrix required` or `full matrix not required`, and exits 0 for both. Exit 2 is a usage
or git problem (no base ref), never a verdict. The gate's last stage runs it through
ci/jenkins-risky.sh. Stdlib only.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TABLE_FILE = REPO_ROOT / "ci" / "risky-paths"

REQUIRED = "full matrix required"
NOT_REQUIRED = "full matrix not required"


class RiskyError(Exception):
    """A usage or git problem, reported as exit 2."""


def read_table(text: str) -> list[str]:
    """The globs of a table: one per line, blank and `#` lines dropped."""
    return [line.strip() for line in text.splitlines()
            if line.strip() and not line.strip().startswith("#")]


def glob_regex(glob: str) -> re.Pattern[str]:
    """A glob as a regex over a posix path: `**` crosses `/`, `*` and `?` do not, and a
    trailing `/` names the whole directory."""
    if glob.endswith("/"):
        glob += "**"
    out = []
    i = 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def risky_matches(paths: Iterable[str], globs: Iterable[str]) -> list[tuple[str, str]]:
    """(path, first glob that matches it) for each risky path, in path order."""
    compiled = [(g, glob_regex(g)) for g in globs]
    found = []
    for path in paths:
        path = path.strip().removeprefix("./")
        if not path:
            continue
        for glob, rx in compiled:
            if rx.match(path):
                found.append((path, glob))
                break
    return found


def verdict_lines(paths: Iterable[str], globs: Iterable[str]) -> list[str]:
    found = risky_matches(paths, globs)
    lines = [f"risky: {path} matches {glob}" for path, glob in found]
    lines.append(REQUIRED if found else NOT_REQUIRED)
    return lines


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if done.returncode != 0:
        raise RiskyError(f"git {' '.join(args)}: {done.stderr.strip()}")
    return done.stdout


def base_ref(root: Path, wanted: str | None) -> str:
    """The ref to diff against: `wanted`, else origin/main, else the local main."""
    candidates = [wanted] if wanted else ["origin/main", "main"]
    for ref in candidates:
        done = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "-q",
                               f"{ref}^{{commit}}"], capture_output=True, text=True)
        if done.returncode == 0:
            return ref
    raise RiskyError(f"no base ref to compare against ({' or '.join(candidates)}): "
                     "fetch main first")


def changed_paths(root: Path, base: str) -> list[str]:
    """Paths changed on HEAD since it left `base` (committed, staged and unstaged, plus
    untracked files, so a local run sees the work in progress)."""
    mb = _git(root, "merge-base", base, "HEAD").strip()
    paths = set(_git(root, "diff", "--name-only", "--no-renames", mb).split("\n"))
    paths |= set(_git(root, "ls-files", "--others", "--exclude-standard").split("\n"))
    return sorted(p for p in paths if p)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--base", help="the ref to compare against (default origin/main, else main)")
    ap.add_argument("--paths-file", help="changed paths from this file instead of git")
    ap.add_argument("--table", default=str(TABLE_FILE), help="the glob table")
    ap.add_argument("--root", default=str(REPO_ROOT), help="the repository to diff")
    args = ap.parse_args(argv)
    try:
        globs = read_table(Path(args.table).read_text(encoding="utf-8"))
        if args.paths_file:
            text = sys.stdin.read() if args.paths_file == "-" else Path(args.paths_file).read_text()
            paths = text.splitlines()
        else:
            root = Path(args.root)
            paths = changed_paths(root, base_ref(root, args.base))
    except (RiskyError, OSError) as err:
        print(f"risky_paths: {err}", file=sys.stderr)
        return 2
    print("\n".join(verdict_lines(paths, globs)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
