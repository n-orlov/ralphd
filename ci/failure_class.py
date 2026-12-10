#!/usr/bin/env python3
"""ci/failure_class.py -- classify one failed try of a Jenkinsfile node block (docs/ci.md "Retry").

The Jenkinsfile's `twoTries` runs a node block once more on another agent only when the failed try was
an infrastructure failure: the agent, its tools or its network failed, not the code under test. A test
failure (an assertion, a test that ran past `--timeout`, a lint finding) is never run again. This reads
what a failed try leaves on its node, while the node's workspace still holds it, and prints one line:

    <class><TAB><case>: <detail>

where <class> is `infrastructure` or `test`, and <case> names why. The infrastructure cases:

    agent-lost            the agent went away mid-try (Jenkins' own error text names it)
    health-check-failed   ci/node-health failed the node (exit status 75, or its `node-health: FAIL` line)
    prepare-failed        Prepare's own node block failed (it runs no test)
    image-pull-failed     an image could not be pulled (a registry, a network or a rate limit)
    wheelhouse-failed     the wheelhouse could not be built, found or installed from
    xdist-worker-crash    more xdist workers crashed than `--max-worker-restart` allows, each under a
                          different test
    no-junit              the try ended with no junit at all (none written, or none readable)
    bound-before-tests    the stage bound fired before any test ran

Everything else is `test`: `test-timeout` (pytest-timeout ended a test and said so), `test-crash` (one test
ended its xdist worker on more than one run), `test-failure` (any other failure, including a test failure
whose output happens to mention a pull, a wheelhouse or a crashed worker). The order below is the rule: a
test that ran and failed is never disguised as infrastructure, so the markers that only make sense before
the tests start are looked for only when no test case ran.

A worker crash is read from xdist's own records, never from words in the log: xdist writes one junit
error per test a crashed worker was running, whose whole text is `worker 'gwN' crashed while running
'<nodeid>'` (a test cannot make its own failure read exactly that; its traceback is in the text). Under
`--dist loadfile` xdist runs a crashed worker's test again on the replacement worker. A test that ran
past `--timeout` under pytest-timeout's `thread` method ends its worker with `os._exit` and loses its
stack dump with the worker, so it shows as that one test crashing worker after worker until
`--max-worker-restart` is spent: the same test in two or more crash records is `test-crash`. Workers that
crashed under different tests, more of them than `--max-worker-restart` allows, are the node's fault
(memory, a killed process): `xdist-worker-crash`. Without -q xdist also prints `[gwN] node down:` for a
worker that crashed between tests; those lines are counted only when no test case failed, so no printed
line can turn a failed test into a retry.

    ci/failure_class.py [--status N] [--junit FILE_OR_GLOB]... [--log FILE_OR_GLOB]...
                        [--error-file FILE] [--kind shard|lint|prepare|images|wheelhouse] [--bound]
                        [--max-worker-restart N]

--status      the exit status of the step that failed (Jenkins: `script returned exit code N`)
--junit       junit XML files the try wrote (globs are expanded here); none found is `no junit`
--log         log files of the try; only the last TAIL_LINES lines are read
--error-file  Jenkins' own error text for the failure (a file, so no quoting reaches a shell)
--kind        shard (default: a pytest lane), lint (a lane that writes no junit, so none is expected),
              or one of Prepare's own blocks (prepare, images, wheelhouse), which run no test
--bound       the stage bound fired
--max-worker-restart  the lane's pytest-xdist `--max-worker-restart` (default MAX_WORKER_RESTART, every lane's)

Exit status 0 with the line on stdout; 2 for a usage error. Stdlib only.
"""
from __future__ import annotations

import argparse
import glob
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

INFRASTRUCTURE = "infrastructure"
TEST = "test"

# ci/node-health exits with this status when the node fails a check.
HEALTH_STATUS = 75
TAIL_LINES = 2000
TAIL_BYTES = 1 << 20

KINDS = ("shard", "lint", "prepare", "images", "wheelhouse")
# The blocks of Prepare itself, each with the case a failure of it is.
PREPARE_KINDS = {"prepare": "prepare-failed", "images": "image-pull-failed", "wheelhouse": "wheelhouse-failed"}

# Jenkins' own wording when a node goes away under a running block (the error text, or the console).
AGENT_LOST = (
    "was marked offline", "went offline during the build", "was removed", "has been removed", "was deleted",
    "ChannelClosedException", "ClosedChannelException", "Unable to create live FilePath",
    "RemovedNodeCause", "Cannot contact ", "Connection was broken", "Remote call on ",
)
HEALTH = ("node-health: FAIL",)
# What a failed image pull and a failed wheelhouse print (docker, ci/jenkins-lane.sh, ci/wheelhouse.py, pip).
IMAGE_PULL = (
    "pull access denied", "toomanyrequests", "error pulling image", "failed to pull image", "TLS handshake timeout",
    "Error response from daemon: Get ", "is not on this agent and no IMAGE_REGISTRY", "manifest unknown",
)
WHEELHOUSE = (
    "is not a complete wheelhouse", "cannot read the wheelhouse marker", "ci/jenkins-wheelhouse.sh:",
    "the lane has no wheelhouse", "No matching distribution found", "Could not find a version that satisfies",
)
# Every lane runs pytest with `--max-worker-restart=2` (ci/jenkins-tier.sh, ci/verify_task.py, ci/mutation.py).
MAX_WORKER_RESTART = 2
# xdist's crash record: the whole text of the junit error it writes for the test a crashed worker was running.
CRASH_RECORD = re.compile(r"worker 'gw\d+' crashed while running '(?P<nodeid>[^\n]+)'")
# xdist's own line for any crashed worker, printed even under -q (after the progress dots, or alone).
NODE_DOWN = re.compile(r"^[.FEsxXp]*\[gw\d+\] node down: ", re.MULTILINE)
# pytest-timeout's own words: a test that ran past `--timeout` is a test failure, even when it took its worker down.
TEST_TIMEOUT = ("from pytest-timeout", "+ Timeout +")
# pytest refused to start or broke while collecting: the tree is at fault, not the node.
PYTEST_REFUSED = (
    "ImportError while loading conftest", "INTERNALERROR>", "error: unrecognized arguments", "ERROR: usage:",
    "SyntaxError:",
)


@dataclass(frozen=True)
class Junit:
    """What the try's junit files say: how many test cases ran, which failed, and the failure messages."""
    files: int
    unreadable: int
    cases: int
    failed: int
    messages: tuple[str, ...]
    crashed: tuple[str, ...] = ()  # the node id of each xdist crash record, one per crashed worker


def read_junit(files: Iterable[Path]) -> Junit:
    n = bad = cases = failed = 0
    messages: list[str] = []
    crashed: list[str] = []
    for path in files:
        n += 1
        try:
            root = ET.parse(path).getroot()
        except (ET.ParseError, OSError):
            bad += 1
            continue
        for case in root.iter("testcase"):
            cases += 1
            for child in case:
                if child.tag in ("failure", "error"):
                    failed += 1
                    messages.append((child.get("message") or "") + " " + (child.text or "")[:400])
                    record = CRASH_RECORD.fullmatch((child.text or "").strip())
                    if record:
                        crashed.append(record["nodeid"])
                    break
    return Junit(n, bad, cases, failed, tuple(messages), tuple(crashed))


def tail(path: Path) -> str:
    """The last TAIL_LINES lines (at most TAIL_BYTES) of a log; '' when it cannot be read."""
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - TAIL_BYTES))
            data = fh.read()
    except OSError:
        return ""
    return "\n".join(data.decode("utf-8", "replace").splitlines()[-TAIL_LINES:])


def _hit(text: str, markers: Sequence[str]) -> str:
    return next((m for m in markers if m in text), "")


def classify(*, status: int | None, junit: Junit, log: str, error: str, kind: str = "shard",
             bound: bool = False, max_worker_restart: int = MAX_WORKER_RESTART) -> tuple[str, str]:
    """The class and the reason (`<case>: <detail>`) of one failed try."""
    if kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r}")
    seen = error + "\n" + log

    def infra(case: str, detail: str) -> tuple[str, str]:
        return INFRASTRUCTURE, f"{case}: {detail}"

    def test(case: str, detail: str) -> tuple[str, str]:
        return TEST, f"{case}: {detail}"

    # Jenkins' own account of the node comes first: nothing a test printed can say an agent was lost.
    hit = _hit(error, AGENT_LOST)
    if hit:
        return infra("agent-lost", f"Jenkins reported {hit.strip()!r}")
    if kind in PREPARE_KINDS:
        return infra(PREPARE_KINDS[kind], f"{kind} runs no test and its block failed"
                     + (f" (exit status {status})" if status is not None else ""))
    ran = junit.cases > 0
    # What pytest itself says about the tests that did run.
    hit = _hit("\n".join(junit.messages) + "\n" + log, TEST_TIMEOUT)
    if hit:
        return test("test-timeout", f"a test ran past --timeout ({hit.strip()!r})")
    # Crashed xdist workers, from xdist's own records (see the module docstring).
    if junit.crashed:
        nodeid, runs = Counter(junit.crashed).most_common(1)[0]
        if runs > 1:
            return test("test-crash", f"{nodeid!r} ended its xdist worker on each of its {runs} runs (a test past "
                        "--timeout under pytest-timeout's thread method ends its worker this way)")
    crashes = len(junit.crashed)
    if junit.failed == len(junit.crashed):
        # No test failed on its own, so xdist's node-down lines may add the workers that crashed between tests.
        crashes = max(crashes, len(NODE_DOWN.findall(log)))
    if crashes > max_worker_restart:
        return infra("xdist-worker-crash", f"{crashes} xdist workers crashed, each under a different test, more "
                     f"than --max-worker-restart={max_worker_restart} allows")
    if junit.failed:
        return test("test-failure", f"{junit.failed} of {junit.cases} test cases failed")
    # No test failed. Before any test ran, the node's own faults are looked for.
    if not ran:
        if status == HEALTH_STATUS or _hit(seen, HEALTH):
            return infra("health-check-failed", f"ci/node-health failed this node (exit status {status})")
        if _hit(log, PYTEST_REFUSED):
            return test("test-failure", f"pytest did not run the tests ({_hit(log, PYTEST_REFUSED).strip()!r})")
        hit = _hit(seen, IMAGE_PULL)
        if hit:
            return infra("image-pull-failed", f"an image could not be pulled ({hit.strip()!r})")
        hit = _hit(seen, WHEELHOUSE)
        if hit:
            return infra("wheelhouse-failed", f"the wheelhouse could not be used ({hit.strip()!r})")
        if kind == "lint":
            return test("test-failure", "the lint lane failed (it writes no junit)"
                        + (f", exit status {status}" if status is not None else ""))
        if bound:
            return infra("bound-before-tests", "the stage bound fired before any test ran")
        what = ("no junit file" if not junit.files else
                "no readable junit file" if junit.unreadable == junit.files else "a junit file with no test case")
        return infra("no-junit", f"the try left {what}"
                     + (f", exit status {status}" if status is not None else ""))
    return test("test-failure", "the step failed after the tests ran, none of them failed"
                + (f" (exit status {status})" if status is not None else ""))


def _paths(patterns: Iterable[str]) -> list[Path]:
    found: list[Path] = []
    for pattern in patterns:
        found.extend(Path(p) for p in sorted(glob.glob(pattern)) if Path(p).is_file())
    return found


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ci/failure_class.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--status", type=int)
    ap.add_argument("--junit", action="append", default=[])
    ap.add_argument("--log", action="append", default=[])
    ap.add_argument("--error-file")
    ap.add_argument("--kind", choices=KINDS, default="shard")
    ap.add_argument("--bound", action="store_true")
    ap.add_argument("--max-worker-restart", type=int, default=MAX_WORKER_RESTART)
    args = ap.parse_args(argv)
    error = ""
    if args.error_file:
        try:
            error = Path(args.error_file).read_text(errors="replace")
        except OSError:
            error = ""
    log = "\n".join(tail(p) for p in _paths(args.log))
    cls, reason = classify(status=args.status, junit=read_junit(_paths(args.junit)), log=log, error=error,
                           kind=args.kind, bound=args.bound, max_worker_restart=args.max_worker_restart)
    print(f"{cls}\t{' '.join(reason.split())}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
