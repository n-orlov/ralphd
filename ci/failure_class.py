#!/usr/bin/env python3
"""ci/failure_class.py -- classify one failed try of a Jenkinsfile node block (docs/ci.md "Retry").

The Jenkinsfile's `twoTries` runs a node block once more on another agent only when the failed try was
an infrastructure failure: the agent, its tools or its network failed, not the code under test. A test
failure (an assertion, a test that ran past `--timeout`, a lint finding) is never run again. This reads
what a failed try leaves on its node, while the node's workspace still holds it, and prints one line:

    <class><TAB><case>: <detail>

where <class> is `infrastructure` or `test`, and <case> names why. The infrastructure cases:

    agent-lost            the agent went away mid-try (Jenkins' own error text names it); never with --node-judged
    health-check-failed   ci/node-health failed the node (exit status 75, or its `node-health: FAIL` line; with
                          --node-judged, only that line)
    prepare-failed        Prepare's own node block failed (it runs no test)
    image-pull-failed     an image could not be pulled (a registry, a network or a rate limit)
    wheelhouse-failed     the wheelhouse could not be built, found or installed from
    xdist-worker-crash    more xdist workers were lost than `--max-worker-restart` allows and no test ran past
                          `--timeout`, from more independent causes than the limit: each different test a worker
                          died under counts once, each worker lost holding no test counts once, and there is no
                          `test-timeout` record (ci/xdist_evidence.py)
    no-junit              the try ended with no junit at all (none written, or none readable), whatever the log
                          says: pytest that refused to start (a conftest that does not import, an unknown option,
                          an internal error) writes none either, so it is run once more and fails again there
    bound-before-tests    the stage bound fired before any test ran
    disk-budget-exceeded  a mutation shard stopped itself because the node's disk was running out (its
                          `disk budget exceeded` line, ci/mutation.py), or its disk check failed before it started
    no-space              the log says `No space left on device` and no test case failed: the node's disk filled
                          under the step (a result or coverage file that could not be written)
    environment-error     the log names another environment error (`Input/output error`, `Read-only file system`,
                          `Disk quota exceeded`, `Too many open files in system`) and no test case failed
    name-resolution-failed  the log carries a failed name lookup (`Temporary failure in name resolution`, `Name or
                          service not known`, `Could not resolve host`, `getaddrinfo ENOTFOUND`, `getaddrinfo
                          EAI_AGAIN`, `nodename nor servname provided`, `Failed to resolve`) and no test case
                          failed: the node's network failed under the step
    shard-infrastructure  a mutation shard stopped on another infrastructure failure of its node (its
                          `mutation.py: infrastructure failure` line, such as the memory-stall watchdog's) and no
                          test case failed

When no test case failed and the log holds a shard's stop line, the last one (the shard prints it as it exits) names
the cause, and that cause alone decides between disk-budget-exceeded, no-space, environment-error and
shard-infrastructure (`shard_stop`): a failed case's assertion that quotes a different error never changes it.

Everything else is `test`: `test-timeout` (a test ran past `--timeout`: a `test-timeout` evidence record, a failed
test case whose message is pytest-timeout's own `Timeout (>Ns) from pytest-timeout.`, or, only in a try that left
no session evidence and no failed case other than an xdist crash record, the whole `+++ Timeout +++` line
pytest-timeout's thread method writes around its stack dump: beside an ordinary failed case it is that case's text), `test-crash` (an xdist
worker died while running a test and nothing says the node lost it), `test-failure` (any other failure, including a
test failure whose output happens to mention a pull, a wheelhouse or a crashed worker, a collection error, which
pytest writes to the junit as a failed case, and a failing lint lane, which writes no junit by design). The order below is the rule: a
test that ran and failed is never disguised as infrastructure, so the markers that only make sense before
the tests start are looked for only when no test case ran.

A worker that died running a test leaves xdist's own junit error, whose whole text is `worker 'gwN' crashed
while running '<nodeid>'` (a test cannot make its own failure read exactly that; its traceback is in the text).
That record cannot say why the worker died: a test past `--timeout` under pytest-timeout's `thread` method ends
its worker with `os._exit(1)` and its stack dump dies with the worker, exactly as when the kernel kills the
worker under that test. So the classifier reads what ci/xdist_evidence.py puts in the junit (the `ralphd.evidence`
properties whose `token` is the file's `ralphd.evidence.session`, never a word of the log):

* a `test-timeout` record: a test ran past `--timeout`, however many workers that took down: `test-timeout`;
* crash records and no `test-timeout` record, the `summary` over the limit, no other failed test case and more
  independent losses than the limit allows -- the different tests lost under, plus the workers lost holding no
  test (the summary's `down` less the crash records) -- the node lost them, `xdist-worker-crash`; one test that
  ends its worker on every run (one cause), or a loss within the limit, is `test-crash`;
* no failed test case: the `summary`'s `down` against its `limit` (the log's `[gwN] node down:` lines count only
  for a try whose junit has no summary, i.e. a lane that did not load the plugin), `xdist-worker-crash`.

Text a test prints (`maximum crashed workers reached`, a forged evidence line) is no evidence, so it never turns a
failed test into a retry. Nor does text in the log keep a retry from one: where the junit holds the session's
evidence, a warning or a test's output that quotes pytest-timeout (`+ Timeout +`, `from pytest-timeout`) is not
read, and the plugin's records alone say whether a test ran past `--timeout`.

    ci/failure_class.py [--status N] [--junit FILE_OR_GLOB]... [--log FILE_OR_GLOB]...
                        [--error-file FILE] [--kind shard|lint|prepare|images|wheelhouse] [--bound]
                        [--max-worker-restart N] [--node-judged]

--status      the exit status of the step that failed (Jenkins: `script returned exit code N`)
--junit       junit XML files the try wrote (globs are expanded here); none found is `no junit`
--log         log files of the try; only the last TAIL_LINES lines are read
--error-file  Jenkins' own error text for the failure (a file, so no quoting reaches a shell)
--node-judged the pipeline judges its node's faults itself (ci/mutation.Jenkinsfile: a lost agent by Jenkins' own
              agent() condition, an unhealthy node by its own ci/node-health step), so no error text makes a try
              `agent-lost` and exit status 75 alone (a mutation shard's infrastructure exit too) makes none
              `health-check-failed`: only the script's own `node-health: FAIL` line does
--kind        shard (default: a pytest lane), lint (a lane that writes no junit, so none is expected),
              or one of Prepare's own blocks (prepare, images, wheelhouse), which run no test
--bound       the stage bound fired
--max-worker-restart  the lane's pytest-xdist `--max-worker-restart` (default MAX_WORKER_RESTART, every lane's)

Exit status 0 with the line on stdout; 2 for a usage error. Stdlib only.
"""
from __future__ import annotations

import argparse
import glob
import json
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
# ci/mutation.py's INFRASTRUCTURE_EXIT: a shard that stopped on its node, its stop line the last thing it printed.
SHARD_STOP_STATUS = 75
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
# ci/mutation.py's own line for a shard it stopped on an infrastructure failure (its INFRASTRUCTURE_MARKER).
SHARD_INFRASTRUCTURE = ("mutation.py: infrastructure failure",)
# What a failed image pull and a failed wheelhouse print (docker, ci/jenkins-lane.sh, ci/wheelhouse.py, pip).
IMAGE_PULL = (
    "pull access denied", "toomanyrequests", "error pulling image", "failed to pull image", "TLS handshake timeout",
    "Error response from daemon: Get ", "is not on this agent and no IMAGE_REGISTRY", "manifest unknown",
)
WHEELHOUSE = (
    "is not a complete wheelhouse", "cannot read the wheelhouse marker", "ci/jenkins-wheelhouse.sh:",
    "the lane has no wheelhouse", "No matching distribution found", "Could not find a version that satisfies",
)
# A mutation shard's own stop for the disk (ci/mutation.py DISK_BUDGET_MARKER), and the words of ENOSPC.
DISK_BUDGET = ("disk budget exceeded",)
NO_SPACE = ("No space left on device",)
# The other environment errors a mutation shard reports as infrastructure (ci/mutation.py ENVIRONMENT_ERRNOS), in
# the words of their errno: the storage failed, the file system went read-only, a quota or the file table ran out.
ENVIRONMENT_ERROR = ("Input/output error", "Read-only file system", "Disk quota exceeded",
                     "Too many open files in system")
# What a failed name lookup prints (glibc, curl, node, macOS, pip/urllib3): the node's network, never the code under
# test, so a stage that would otherwise be a test failure with no failed test case is infrastructure.
NAME_RESOLUTION = (
    "Temporary failure in name resolution", "Name or service not known", "Could not resolve host",
    "getaddrinfo ENOTFOUND", "getaddrinfo EAI_AGAIN", "nodename nor servname provided", "Failed to resolve",
)
# Every lane runs pytest with `--max-worker-restart=2` (ci/jenkins-tier.sh, ci/verify_task.py, ci/mutation.py).
MAX_WORKER_RESTART = 2
# xdist's crash record: the whole text of the junit error it writes for the test a dead worker was running.
CRASH_RECORD = re.compile(r"worker 'gw\d+' crashed while running '(?P<nodeid>[^\n]+)'")
# xdist's own line for any worker that went down, printed even under -q (after the progress dots, or alone).
NODE_DOWN = re.compile(r"^[.FEsxXp]*\[gw\d+\] node down: ", re.MULTILINE)
# ci/xdist_evidence.py's junit properties (the records, and the session's token that makes them this session's).
EVIDENCE = "ralphd.evidence"
EVIDENCE_SESSION = "ralphd.evidence.session"
# pytest-timeout's own output (pytest-timeout 2.x), a test failure even when it took its worker down: the message of
# the test case its `signal` method fails (`Timeout (>Ns) from pytest-timeout.`), and the title line its `thread`
# method writes around its stack dump (`terminal.sep("+", title="Timeout")`: a whole line, at most after the progress
# characters of the line it interrupts). The title is read from the log only when the try left no session evidence
# (ci/xdist_evidence.py records every thread-method timeout), so text in a warning or a test's output never counts.
TIMEOUT_FAILURE = re.compile(r"Timeout \(>[0-9.]+s\) from pytest-timeout\.")
FAILURES_SHOWN = 3  # how many failed test cases a reason names
FAILURE_CHARS = 160  # how much of a failed case's own message the reason keeps
TIMEOUT_TITLE = re.compile(r"^[.FEsxXp]*\++ Timeout \++[ \t]*$", re.MULTILINE)


@dataclass(frozen=True)
class Junit:
    """What the try's junit files say: how many test cases ran, which failed, and the failure messages."""
    files: int
    unreadable: int
    cases: int
    failed: int
    messages: tuple[str, ...]
    crashed: tuple[str, ...] = ()  # the node id of each xdist crash record, one per worker that died under a test
    timeouts: tuple[tuple[str, str], ...] = ()  # (worker, node id) of each `test-timeout` evidence record of the session
    summary: dict | None = None  # the session's `summary` evidence record (down, limit, exceeded, timeouts), when it left one
    timed_out: tuple[str, ...] = ()  # each failed test case (not a crash record) whose message is pytest-timeout's own
    failures: tuple[str, ...] = ()  # each failed test case: `classname::name`, then the first line of its own message


def read_evidence(root: ET.Element) -> list[dict]:
    """The `ralphd.evidence` records of one junit file (ci/xdist_evidence.py) that belong to its session.

    They are properties of the test suite, which a test cannot write to, and a record counts only when its
    `token` is the one the file's `ralphd.evidence.session` property names: the session's own random value."""
    token = ""
    values: list[str] = []
    for prop in root.iter("property"):
        if prop.get("name") == EVIDENCE_SESSION:
            token = prop.get("value") or ""
        elif prop.get("name") == EVIDENCE:
            values.append(prop.get("value") or "")
    found: list[dict] = []
    for value in values if token else ():
        try:
            record = json.loads(value)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("token") == token and record.get("v") == 1:
            found.append(record)
    return found


def read_junit(files: Iterable[Path]) -> Junit:
    n = bad = cases = failed = 0
    messages: list[str] = []
    crashed: list[str] = []
    timeouts: list[tuple[str, str]] = []
    summary: dict | None = None
    timed_out: list[str] = []
    failures: list[str] = []
    for path in files:
        n += 1
        try:
            root = ET.parse(path).getroot()
        except (ET.ParseError, OSError):
            bad += 1
            continue
        for record in read_evidence(root):
            if record.get("kind") == "test-timeout":
                timeouts.append((str(record.get("worker")), str(record.get("nodeid"))))
            elif record.get("kind") == "summary":
                summary = record
        for case in root.iter("testcase"):
            cases += 1
            for child in case:
                if child.tag in ("failure", "error"):
                    failed += 1
                    first = " ".join((child.get("message") or "").split("\n")[0].split())[:FAILURE_CHARS]
                    failures.append(f"{case.get('classname')}::{case.get('name')}" + (f" - {first}" if first else ""))
                    messages.append((child.get("message") or "") + " " + (child.text or "")[:400])
                    record = CRASH_RECORD.fullmatch((child.text or "").strip())
                    if record:
                        crashed.append(record["nodeid"])
                    elif TIMEOUT_FAILURE.search(child.get("message") or ""):
                        timed_out.append(f"{case.get('classname')}::{case.get('name')}")
                    break
    return Junit(n, bad, cases, failed, tuple(messages), tuple(crashed), tuple(timeouts), summary, tuple(timed_out),
                 tuple(failures))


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


# The cause a mutation shard's own stop line names right after its marker (ci/mutation.py: its disk stop, then the
# words of ENVIRONMENT_ERRNOS), longest first, and the case each one is. Any other cause (a memory stall) is
# `shard-infrastructure`.
SHARD_CAUSES = (
    ("disk budget exceeded", "disk-budget-exceeded", "the shard stopped for its disk"),
    ("no space left on device (disk quota exceeded)", "environment-error", "the node's storage failed under the step"),
    ("no space left on device", "no-space", "the node's disk filled under the step"),
    ("input/output error", "environment-error", "the node's storage failed under the step"),
    ("read-only file system", "environment-error", "the node's storage failed under the step"),
    ("too many open files in the system", "environment-error", "the node's storage failed under the step"),
)


def shard_stop(text: str) -> tuple[str, str] | None:
    """(case, detail) of the last `mutation.py: infrastructure failure: <cause>` line in the text, or None. The shard
    prints it once, as it exits, so the last one is its own; the case comes from the cause that line names."""
    marker = SHARD_INFRASTRUCTURE[0]
    line = next((line.strip() for line in reversed(text.splitlines()) if marker in line), "")
    if not line:
        return None
    cause = line.split(marker, 1)[1].lstrip(" :").lower()
    for words, case, detail in SHARD_CAUSES:
        if cause.startswith(words):
            return case, f"{detail} ({line!r})"
    return "shard-infrastructure", f"the shard stopped on an infrastructure failure of its node ({line!r})"


def classify(*, status: int | None, junit: Junit, log: str, error: str, kind: str = "shard",
             bound: bool = False, max_worker_restart: int = MAX_WORKER_RESTART,
             node_judged: bool = False) -> tuple[str, str]:
    """The class and the reason (`<case>: <detail>`) of one failed try. node_judged: the pipeline establishes a
    lost agent and an unhealthy node itself (--node-judged), so neither is read from the error text or the status."""
    if kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r}")
    seen = error + "\n" + log

    def infra(case: str, detail: str) -> tuple[str, str]:
        return INFRASTRUCTURE, f"{case}: {detail}"

    def test(case: str, detail: str) -> tuple[str, str]:
        return TEST, f"{case}: {detail}"

    # Jenkins' own account of the node comes first: nothing a test printed can say an agent was lost.
    hit = "" if node_judged else _hit(error, AGENT_LOST)
    if hit:
        return infra("agent-lost", f"Jenkins reported {hit.strip()!r}")
    if kind in PREPARE_KINDS:
        return infra(PREPARE_KINDS[kind], f"{kind} runs no test and its block failed"
                     + (f" (exit status {status})" if status is not None else ""))
    ran = junit.cases > 0
    # What the plugin ci/xdist_evidence.py wrote down, when the lane loaded it (`junit.summary` is set only then).
    evidence = junit.summary
    if junit.timeouts:
        who = ", ".join(sorted(f"{nodeid} in {worker}" for worker, nodeid in set(junit.timeouts))[:3])
        return test("test-timeout", f"{len(junit.timeouts)} test(s) ran past --timeout under pytest-timeout's thread "
                    f"method and ended their workers ({who})")
    # A test case pytest-timeout's signal method failed: the junit's own failure message.
    if junit.timed_out:
        return test("test-timeout", f"{len(junit.timed_out)} test(s) ran past --timeout and pytest-timeout failed them "
                    f"({', '.join(sorted(set(junit.timed_out))[:3])})")
    # A mutation shard that exited SHARD_STOP_STATUS with its own stop line took its cause from what its pass raised
    # (typed errors, its disk watch), never from what its tests wrote, and printed that line last, as it exits: the
    # line decides the case before the log is scanned for any line a test may have quoted beside it (pytest-timeout's
    # title, xdist's node-down lines, another error's words).
    if status == SHARD_STOP_STATUS:
        stopped = shard_stop(seen)
        if stopped:
            return infra(*stopped)
    # Only a try with no session evidence (no junit, or a lane that did not load the plugin) is read for the title
    # pytest-timeout's thread method writes: with evidence, the plugin's records are the whole account of timeouts.
    # A whole title line is pytest-timeout's only when it took its pytest down with it: a worker (xdist's crash record)
    # or the process (no junit, or none with a failed case). Beside a failed case that is neither, it is the case's
    # own text (a fixture, a diff the test printed), and the case is reported as what it is, below.
    if evidence is None and (junit.crashed or not junit.failed):
        title = TIMEOUT_TITLE.search(log)
        if title:
            return test("test-timeout", f"a test ran past --timeout (pytest-timeout's line {title[0].strip()!r})")
    # xdist workers that died under a test, from xdist's own records (see the module docstring).
    if junit.crashed:
        tests = Counter(junit.crashed)
        nodeid, runs = tests.most_common(1)[0]
        limit = evidence.get("limit") if evidence else None
        # The independent causes of the losses: each different test a worker died under (a test that ends its
        # worker on every run is one cause however often xdist ran it again), and each worker that went down
        # holding no test (the summary's `down` less the crash records: only the node can have taken those).
        idle = max(0, int(evidence.get("down") or 0) - len(junit.crashed)) if evidence else 0
        if (evidence and evidence.get("exceeded") and isinstance(limit, int) and junit.failed == len(junit.crashed)
                and len(tests) + idle > limit):
            return infra("xdist-worker-crash", f"{evidence.get('down')} xdist workers were lost, under {len(tests)} "
                         f"different tests and {idle} holding no test, none of them past --timeout: more independent "
                         f"losses than --max-worker-restart={limit} allows")
        return test("test-crash", f"{len(junit.crashed)} xdist worker(s) died running {len(tests)} test(s), "
                    f"{nodeid!r} on {runs} run(s)")
    if junit.failed:
        # What the failed cases said is their own report, never read for the node's faults: only the junit's count of
        # failed cases decides this, so a case that quotes a disk diagnostic in its assertion is still a test failure.
        shown = "; ".join(junit.failures[:FAILURES_SHOWN])
        more = junit.failed - min(junit.failed, FAILURES_SHOWN)
        return test("test-failure", f"{junit.failed} of {junit.cases} test cases failed"
                    + (f" ({shown}{f'; and {more} more' if more else ''})" if shown else ""))
    # No test case failed: a worker that went down held no test, so only the node can have taken it.
    if evidence:
        down, max_worker_restart = int(evidence.get("down") or 0), evidence.get("limit")
        if max_worker_restart is None:
            max_worker_restart = down
    else:
        down = len(NODE_DOWN.findall(log))
    if down > max_worker_restart:
        return infra("xdist-worker-crash", f"{down} xdist workers went down running no test, more than "
                     f"--max-worker-restart={max_worker_restart} allows")
    # No test case failed. A mutation shard that stopped on its node names the cause itself, in its own last line
    # (`mutation.py: infrastructure failure: <cause>: ...`, printed as it exits, after everything its tests wrote): that
    # line decides the case, never another line of the log that quotes a different error (a test's assertion text).
    stopped = shard_stop(seen)
    if stopped:
        case, detail = stopped
        return infra(case, detail)
    # Otherwise the node's disk running out is the node's fault (a test case that failed with the same words in its
    # message was a test failure above, and never reaches here).
    hit = _hit(seen, DISK_BUDGET)
    if hit:
        return infra("disk-budget-exceeded", f"the shard stopped for its disk ({hit.strip()!r})")
    hit = _hit(seen, NO_SPACE)
    if hit:
        return infra("no-space", f"the node's disk filled under the step ({hit.strip()!r})")
    hit = _hit(seen, ENVIRONMENT_ERROR)
    if hit:
        return infra("environment-error", f"the node's storage failed under the step ({hit.strip()!r})")
    # Before any test ran, the node's own faults are looked for.
    if not ran:
        if (status == HEALTH_STATUS and not node_judged) or _hit(seen, HEALTH):
            failed = next((line.strip() for line in seen.splitlines() if _hit(line, HEALTH)), "")
            return infra("health-check-failed", f"ci/node-health failed this node (exit status {status})"
                         + (f": {failed}" if failed else ""))
        hit = _hit(seen, IMAGE_PULL)
        if hit:
            return infra("image-pull-failed", f"an image could not be pulled ({hit.strip()!r})")
        hit = _hit(seen, WHEELHOUSE)
        if hit:
            return infra("wheelhouse-failed", f"the wheelhouse could not be used ({hit.strip()!r})")
        if kind == "lint":
            hit = _hit(seen, NAME_RESOLUTION)
            if hit:
                return infra("name-resolution-failed", f"a name lookup failed on this node ({hit.strip()!r})")
            return test("test-failure", "the lint lane failed (it writes no junit)"
                        + (f", exit status {status}" if status is not None else ""))
        if bound:
            return infra("bound-before-tests", "the stage bound fired before any test ran")
        # A pytest lane that failed and wrote no junit, whatever its log says: a conftest that does not import, an
        # option pytest refuses or an internal error end pytest before its junit plugin writes anything, exactly as
        # a killed process or a full disk does, so the try is run once more (and fails again if the tree is at fault).
        what = ("no junit file" if not junit.files else
                "no readable junit file" if junit.unreadable == junit.files else "a junit file with no test case")
        return infra("no-junit", f"the try left {what}"
                     + (f", exit status {status}" if status is not None else ""))
    hit = _hit(seen, NAME_RESOLUTION)
    if hit:
        return infra("name-resolution-failed", f"a name lookup failed on this node ({hit.strip()!r})")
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
    ap.add_argument("--node-judged", action="store_true")
    args = ap.parse_args(argv)
    error = ""
    if args.error_file:
        try:
            error = Path(args.error_file).read_text(errors="replace")
        except OSError:
            error = ""
    log = "\n".join(tail(p) for p in _paths(args.log))
    cls, reason = classify(status=args.status, junit=read_junit(_paths(args.junit)), log=log, error=error,
                           kind=args.kind, bound=args.bound, max_worker_restart=args.max_worker_restart,
                           node_judged=args.node_judged)
    print(f"{cls}\t{' '.join(reason.split())}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
