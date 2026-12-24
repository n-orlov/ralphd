"""The in-shard mutation runtime (docs/testing.md "Mutation testing"): `max_children` computed from
the shard's memory, the per-test bound computed from the clean pass, a mutant that fails only by the
bound scored as a timeout, and the memory-stall watchdog over `/proc/pressure/memory`. Memory,
pressure and durations are fake files and values, the watchdog's clock is injected, and nothing
sleeps.
"""

from __future__ import annotations

import functools
import importlib.util
import json
import os
import sys
import threading
from pathlib import Path

import pytest
from tests.event_wait import scaled

pytest_plugins = ["pytester"]

REPO = Path(__file__).resolve().parents[3]
GIB = 2**30


def _load():
    spec = importlib.util.spec_from_file_location("mutation", REPO / "ci" / "mutation.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mutation = _load()


def _memory(tmp_path: Path, *, cgroup: str | None, available_gib: float) -> tuple[int, str]:
    limit = tmp_path / "memory.max"
    if cgroup is not None:
        limit.write_text(cgroup + "\n")
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(f"MemTotal: 999999999 kB\nMemAvailable: {int(available_gib * GIB / 1024)} kB\n")
    return mutation.shard_memory([limit], meminfo)


@pytest.mark.parametrize(
    ("cgroup_gib", "available_gib", "child_gb", "children", "source"),
    [
        (16, 1, 2.0, 6, "cgroup"),  # 16 GiB limit, 2 GiB child: 6.4 -> 6
        (None, 8, 2.0, 3, "MemAvailable"),  # no limit, 8 GiB available: 3.2 -> 3
        (1, 64, 2.5, 1, "cgroup"),  # 1 GiB, 2.5 GiB child: 0.32 -> floored to 1
        (64, 1, 1.0, 6, "cgroup"),  # 64 GiB, 1 GiB child: 51 -> clamped to 6
    ],
)
def test_max_children_is_the_memory_times_point_eight_over_the_child_clamped(
        tmp_path, cgroup_gib, available_gib, child_gb, children, source):
    cgroup = None if cgroup_gib is None else str(cgroup_gib * GIB)
    memory, found = _memory(tmp_path, cgroup=cgroup, available_gib=available_gib)
    assert found == source
    assert mutation.max_children(memory, child_gb) == children


@pytest.mark.parametrize("limit", ["max", "9223372036854771712"])
def test_a_cgroup_without_a_limit_falls_back_to_mem_available(tmp_path, limit):
    memory, source = _memory(tmp_path, cgroup=limit, available_gib=8)
    assert (source, mutation.max_children(memory, 2.0)) == ("MemAvailable", 3)


@pytest.mark.parametrize(("slowest", "bound"), [(1, 10), (5, 20), (50, 120), (0.0, 10), (500, 120)])
def test_the_per_test_bound_is_four_times_the_slowest_clean_test_clamped(slowest, bound):
    assert mutation.per_test_bound([0.2, slowest, 0.4]) == bound
    assert mutation.pytest_command(["t"], per_test_timeout=bound)[-2] == f"--timeout={bound:g}"
    # a run keeps no finished test's tmp_path (pytest's default keeps them all, and the last three sessions)
    assert ["-o", "tmp_path_retention_policy=failed"] == mutation.pytest_command(["t"])[9:11] == list(mutation.RETENTION)


def _print_and_exit(text: str, code: int, evidence: str | None = None):
    """A clean pass that prints `text` and exits `code`; with `evidence` it writes that as the failure evidence file
    the clean pass names (RALPHD_FAILURE_EVIDENCE), as pytest's plugin does once it has started."""
    proof = "" if evidence is None else f"import os; open(os.environ['RALPHD_FAILURE_EVIDENCE'], 'w').write({evidence!r}); "
    return lambda tests: [sys.executable, "-c", f"import sys; {proof}sys.stdout.write({text!r}); sys.exit({code})"]


def _thread_method_expiry(monkeypatch) -> str:
    """What pytest-timeout's thread method (the repo's `timeout_method`) prints when a test runs
    into `--timeout`: its own `timeout_timer`, called in-process on a stand-in item, writing to a
    real terminal writer. Its closing os._exit(1) is caught; the exit status is the 1 the fake run
    below exits with."""
    import io
    from types import SimpleNamespace

    import pytest_timeout
    from _pytest._io import TerminalWriter

    buffer = io.StringIO()
    writer = TerminalWriter(buffer)

    class Exited(Exception):
        pass

    def exit_(code):
        raise Exited(code)

    monkeypatch.setattr(pytest_timeout.os, "_exit", exit_)
    config = SimpleNamespace(get_terminal_writer=lambda: writer,
                             pluginmanager=SimpleNamespace(getplugin=lambda name: None))
    with pytest.raises(Exited):
        pytest_timeout.timeout_timer(SimpleNamespace(config=config),
                                     SimpleNamespace(disable_debugger_detection=True))
    return "tests/unit/test_x.py .." + buffer.getvalue()


def _signal_method_failure(test: str = "tests/unit/test_x.py::test_f") -> str:
    """The short summary line of a test the signal method failed by `--timeout`."""
    import pytest_timeout
    return f"FAILED {test} - Failed: {pytest_timeout.PYTEST_FAILURE_MESSAGE % 10.0}\n"


ASSERTION = "FAILED tests/unit/test_x.py::test_g - AssertionError: assert 1 == 2\n1 failed\n"


def test_a_mutant_whose_only_failing_test_failed_by_the_bound_is_a_timeout_not_a_kill(
        tmp_path, monkeypatch):
    parts = {"thread": _thread_method_expiry(monkeypatch), "signal": _signal_method_failure(),
             "assertion": ASSERTION}
    assert "+ Timeout +" in parts["thread"] and "~ Stack of " in parts["thread"]  # the plugin's own
    expected = {
        "thread": "timeout",  # pytest-timeout's thread method (the repo's setting) ended the run
        "signal": "timeout",
        "assertion": "killed",
        "signal+assertion": "killed",  # a test failed by an assertion too: the mutant was caught
        "assertion+thread": "killed",  # an assertion failure summarised before the bound hit
    }
    seen = {}
    for case in expected:
        output = "".join(parts[name] for name in case.split("+"))
        seen[case] = mutation.run_mutant(tmp_path, tmp_path, "m.x_f__mutmut_1", ["tests/unit/test_x.py"],
                                         command=_print_and_exit(output, 1)).status
    assert seen == expected


def test_a_run_that_is_stopped_or_killed_for_memory_is_never_a_kill(tmp_path):
    stop = threading.Event()
    stop.set()
    forever = lambda tests: [sys.executable, "-c", "import threading; threading.Event().wait()"]  # noqa: E731
    result = mutation.run_mutant(tmp_path, tmp_path, "m.x_f__mutmut_1", ["t"], command=forever,
                                 stop=stop, poll=0.01)
    assert result.status == "aborted"
    with pytest.raises(mutation.CleanPassStopped):  # the shard's clean pass is killed the same way
        mutation.clean_pass(tmp_path, tmp_path, ["t"], tmp_path / "junit.xml", stop=stop,
                            command=forever, poll=0.01)
    # the kernel's OOM killer ends a run by SIGKILL: no test failed, so nothing caught the mutant
    oom = lambda tests: [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"]  # noqa: E731
    run = mutation.run_mutant(tmp_path, tmp_path, "m.x_f__mutmut_1", ["t"], command=oom)
    assert (run.status, run.returncode) == ("suspicious", -9)


class Pressure:
    """A fake /proc/pressure/memory whose `full avg10` follows a script, one value per sleep."""

    def __init__(self, path: Path, values: list[float]) -> None:
        self.path, self.values, self.slept = path, list(values), []
        self.write()

    def write(self) -> None:
        value = self.values[0] if self.values else 0.0
        self.path.write_text("some avg10=70.00 avg60=1.00 avg300=1.00 total=5\n"
                             f"full avg10={value:.2f} avg60=0.00 avg300=0.00 total=5\n")

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        if self.values:
            self.values.pop(0)
        self.write()


def test_three_consecutive_pressure_samples_at_fifty_stop_the_shard(tmp_path):
    fake = Pressure(tmp_path / "memory", [50.0, 50.0, 50.0])
    watchdog = mutation.StallWatchdog(fake.path, log=lambda line: None)
    assert watchdog.watch(fake.sleep) is True
    assert fake.slept == [10.0, 10.0]  # three samples, 10 s apart


def test_two_high_samples_then_a_low_one_do_not(tmp_path):
    fake = Pressure(tmp_path / "memory", [50.0, 50.0, 10.0])
    watchdog = mutation.StallWatchdog(fake.path, log=lambda line: None)
    assert [watchdog.sample(), *(_step(watchdog, fake) for _ in range(2))] == [False, False, False]
    assert watchdog.streak == 0


def _step(watchdog, fake) -> bool:
    fake.sleep(watchdog.interval)
    return watchdog.sample()


def test_a_missing_pressure_file_turns_the_watchdog_off_and_says_so(tmp_path):
    logged: list[str] = []
    watchdog = mutation.StallWatchdog(tmp_path / "absent", log=logged.append)
    assert watchdog.enabled is False
    assert watchdog.watch(lambda seconds: pytest.fail("no sample is taken")) is False
    assert len(logged) == 1 and "watchdog off" in logged[0] and "no PSI" in logged[0]


def _area(tmp_path: Path, count: int = 5) -> Path:
    out = tmp_path / "area"
    (out / "mutants").mkdir(parents=True)
    mutants = [{"id": f"ralphd.engine.pricing.x_cost__mutmut_{i}", "file": "src/ralphd/engine/pricing.py",
                "function": "x_cost", "line": i, "string_literal": i == 4} for i in range(1, count + 1)]
    (out / "manifest.json").write_text(json.dumps({"area": "spend", "mutants": mutants}))
    (out / "mutants" / "mutmut-stats.json").write_text(json.dumps({
        "tests_by_mangled_function_name": {"ralphd.engine.pricing.x_cost": ["tests/unit/test_p.py::test_a"]},
        "duration_by_test": {}, "stats_time": 0}))
    return out


TIMING = mutation.AreaTiming(1.0, 1.0, 2.0, "plan", "plan", "plan")


@pytest.fixture(autouse=True)
def _a_node_with_room(monkeypatch):
    """No test here measures the node's own free disk: every shard's disk watch sees room, whatever
    node runs the test (a gate node with 10 GiB free is under the plan's 6 GiB budget plus the 5 GiB
    floor, and a shard started there would stop before its first mutant). A test of the watch itself
    replaces `disk_usage` again, or hands the shard its own `DiskWatchdog`."""
    monkeypatch.setattr(mutation.shutil, "disk_usage",
                        lambda path: type("Usage", (), {"free": 500 * GIB})())


def test_a_shard_records_its_children_bound_and_each_outcome(tmp_path):
    out = _area(tmp_path)
    seen: dict[str, object] = {}
    statuses = {1: "killed", 2: "survived", 3: "timeout", 5: "no tests"}

    def clean(root, tree, tests, junit, *, stop):
        seen["clean"] = list(tests)
        return 7.5, {"tests/unit/test_p.py::test_a": 5.0}

    def runner(root, tree, mutant_id, tests, **kwargs):
        seen["timeout"] = kwargs["timeout"]
        seen["argv"] = kwargs["command"](tests)
        return mutation.MutantRun(statuses[int(mutant_id.rpartition("_")[2])], None, "")

    result = mutation.run_shard(tmp_path, out, 0, 5, timing=TIMING, memory=(8 * GIB, "MemAvailable"),
                                watchdog=mutation.StallWatchdog(tmp_path / "absent", log=lambda line: None),
                                clean=clean, runner=runner, peak_gb=lambda: 1.25)
    assert (result["max_children"], result["per_test_bound"]) == (3, 20.0)
    assert "--timeout=20" in seen["argv"] and seen["clean"] == ["tests/unit/test_p.py::test_a"]
    assert result["watchdog"]["enabled"] is False
    assert {m["id"].rpartition("_")[2]: m["outcome"] for m in result["mutants"]} == {
        "1": "killed", "2": "survived", "3": "timeout", "4": "string-literal", "5": "uncovered"}
    assert result["measured"]["setup_seconds"] == 7.5 and result["measured"]["peak_child_rss_gb"] == 1.25


def _children_of(tmp_path, timing, peak_gb, memory_gib=6.0):
    """The `max_children` and child RSS a shard records for `timing`, its clean pass peaking at `peak_gb`."""
    tmp_path.mkdir(parents=True)
    out = _area(tmp_path)
    lines: list[str] = []
    result = mutation.run_shard(
        tmp_path, out, 0, 5, timing=timing, memory=(int(memory_gib * GIB), "MemAvailable"),
        watchdog=mutation.StallWatchdog(tmp_path / "absent", log=lambda line: None),
        clean=lambda root, tree, tests, junit, *, stop: (1.0, {}),
        runner=lambda *args, **kwargs: mutation.MutantRun("killed", None, ""),
        peak_gb=lambda: peak_gb, progress_log=lines.append)
    return result, lines


def test_a_shard_sizes_its_children_by_its_measured_child_and_a_later_build_by_its_mutants_peak(
        tmp_path, capsys):
    # (rss source, recorded GB, clean-pass peak GB) -> (children, child GB, source) on 6 GiB: 0.8 x 6 GiB over the child
    checkpoints = {
        # no plan entry: the 2.5 GB fallback would give 1 child; the clean pass's own 0.5 GB gives 9 -> 6
        "measured, small": (("fallback", 2.5, 0.5), (6, 0.5, "clean pass")),
        "measured, mid": (("fallback", 2.5, 1.5), (3, 1.5, "clean pass")),  # 4.8 / 1.5 = 3.2
        "nothing measured": (("fallback", 2.5, 0.0), (1, 2.5, "fallback")),
        "recorded by the plan": (("plan", 2.0, 0.5), (2, 2.0, "plan")),  # the plan's figure stands
    }
    for name, ((rss_source, recorded_gb, measured_gb), expected) in checkpoints.items():
        timing = mutation.AreaTiming(1.0, 1.0, recorded_gb, "plan", "plan", rss_source)
        result, _ = _children_of(tmp_path / name.replace(" ", "-"), timing, measured_gb)
        assert (result["max_children"], result["child_rss_gb"], result["child_rss_source"]) == expected, name
        sizing = [line for line in capsys.readouterr().out.splitlines() if line.startswith("mutation.py: shard:")]
        assert len(sizing) == 1 and f"children={expected[0]} " in sizing[0], name
        assert f"({expected[2]})" in sizing[0], name

    # The clean pass is unmutated code; a mutant may use more memory. On a 1 GiB shard a 0.259 GB
    # clean pass sizes 3 children (0.8 GiB / 0.259), but the mutants then peak at 0.431 GB, where the
    # same formula allows 1. The result records the larger peak, `plan --from` makes it the area's
    # figure, and the next build sizes by it, not by its own clean pass.
    peak = {"gb": 0.259}

    def runner(*args, **kwargs):
        peak["gb"] = 0.431  # what the mutant's run measured: more than the clean pass
        return mutation.MutantRun("killed", 1, "")

    def shard(root: Path, timing):
        root.mkdir(parents=True)
        return mutation.run_shard(
            root, _area(root), 0, 5, timing=timing, memory=(1 * GIB, "cgroup"),
            watchdog=mutation.StallWatchdog(root / "absent", log=lambda line: None),
            clean=lambda root, tree, tests, junit, *, stop: (1.0, {}), runner=runner,
            peak_gb=lambda: peak["gb"], progress_log=lambda line: None)

    first = shard(tmp_path / "estimate-first", mutation.AreaTiming(1.0, 1.0, 2.5, "plan", "plan", "fallback"))
    assert (first["max_children"], first["child_rss_gb"], first["child_rss_source"]) == (3, 0.259, "clean pass")
    assert first["measured"]["peak_child_rss_gb"] == 0.431, "the recorded peak is taken after the mutants ran"

    build = tmp_path / "estimate-build" / "mutation"
    build.mkdir(parents=True)
    (build / "spend.json").write_text(json.dumps(mutation.merge_results([first])))
    plan_file = tmp_path / "estimate-plan.json"
    mutation.rewrite_plan(plan_file, build.parent)
    timing = mutation.area_timing(tmp_path, "spend", mutation.read_plan(plan_file), {})
    assert (timing.peak_rss_gb, timing.rss_source) == (0.431, "plan")

    peak["gb"] = 0.259  # the next build's clean pass measures the same small figure again
    second = shard(tmp_path / "estimate-second", timing)
    assert (second["max_children"], second["child_rss_gb"], second["child_rss_source"]) == (1, 0.431, "plan")


def test_a_stalled_shard_exits_with_the_infrastructure_status_and_writes_no_result(
        tmp_path, monkeypatch, capsys):
    out = _area(tmp_path)
    pressure = tmp_path / "memory"
    Pressure(pressure, [50.0])
    monkeypatch.setattr(mutation, "PRESSURE_FILE", str(pressure))
    monkeypatch.setattr(mutation, "STALL_INTERVAL", 0.0)
    monkeypatch.setattr(mutation, "shard_memory", lambda: (8 * GIB, "MemAvailable"))
    monkeypatch.setattr(mutation, "clean_pass", lambda root, tree, tests, junit, *, stop, **kwargs: (1.0, {}))

    def blocks_until_stopped(root, tree, mutant_id, tests, *, stop, **kwargs):
        stop.wait(30)  # returns the moment the watchdog stops the shard
        return mutation.MutantRun("aborted", None, "")

    monkeypatch.setattr(mutation, "run_mutant", blocks_until_stopped)
    result = tmp_path / "result.json"
    code = mutation.main(["shard", "--root", str(REPO), "--out", str(out), "--start", "0",
                          "--count", "5", "--result", str(result)])
    assert code == mutation.INFRASTRUCTURE_EXIT
    assert mutation.INFRASTRUCTURE_MARKER in capsys.readouterr().err
    assert not result.exists()


class FakeClock:
    """The watchdog's injected clock: a sleep advances simulated time and never waits."""

    def __init__(self, pressure: Path, script: dict[float, float]) -> None:
        self.now, self.pressure, self.script, self.sampled = 0.0, pressure, script, []
        self.write()

    def write(self) -> None:
        value = self.script.get(self.now, 0.0)
        self.pressure.write_text(f"some avg10=0.00 avg60=0.00 avg300=0.00 total=1\n"
                                 f"full avg10={value:.2f} avg60=0.00 avg300=0.00 total=1\n")

    def sleep(self, seconds: float) -> None:
        self.sampled.append(self.now)
        self.now += seconds
        self.write()


@pytest.mark.parametrize(("script", "stalls"), [
    ({0.0: 50.0, 10.0: 50.0, 20.0: 50.0}, True),
    ({0.0: 50.0, 10.0: 50.0, 20.0: 10.0}, False),
])
def test_the_watchdog_watches_the_clean_pass_of_the_shard_setup(tmp_path, script, stalls):
    out = _area(tmp_path)
    clock = FakeClock(tmp_path / "memory", script)
    ran: list[str] = []

    def clean(root, tree, tests, junit, *, stop):
        # the setup blocks until the watchdog stops it, or until simulated second 40 passes
        while not stop.is_set() and clock.now < 40.0:
            stop.wait(0.01)
        if stop.is_set():
            raise mutation.CleanPassStopped("stopped")
        return 1.0, {}

    def runner(root, tree, mutant_id, tests, **kwargs):
        ran.append(mutant_id)
        return mutation.MutantRun("killed", 1, "")

    watchdog = mutation.StallWatchdog(clock.pressure, log=lambda line: None)
    run = lambda: mutation.run_shard(  # noqa: E731
        tmp_path, out, 0, 5, timing=TIMING, memory=(8 * GIB, "MemAvailable"), watchdog=watchdog,
        clean=clean, runner=runner, peak_gb=lambda: 1.0, sleep=clock.sleep)
    if stalls:
        with pytest.raises(mutation.ShardStalled):
            run()
        assert clock.sampled[:2] == [0.0, 10.0] and clock.now == 20.0  # tripped at the third sample
        assert ran == []  # no mutant ran after a stall during setup
    else:
        assert run()["per_test_bound"] == 10.0
        assert watchdog.streak == 0 and ran  # the low sample reset the streak; the shard ran on



class FakeTicker:
    """The progress heartbeat's wait, driven by the test: `tick()` makes one interval pass at once
    (the clock moves on, the heartbeat wakes and prints) and `close()` ends the heartbeat. Nothing
    waits for real time."""

    def __init__(self, clock: "ProgressClock") -> None:
        import queue
        self.clock, self.asked, self.queue = clock, [], queue.Queue()
        self.lines: list[str] = []
        self.printed = threading.Condition()
        self.closed = False

    def log(self, line: str) -> None:
        with self.printed:
            self.lines.append(line)
            self.printed.notify_all()

    def wait(self, seconds: float) -> bool:
        self.asked.append(seconds)
        return self.queue.get() is None

    def tick(self) -> None:
        with self.printed:
            before = len(self.lines)
            self.clock.now += mutation.PROGRESS_INTERVAL
            self.queue.put(True)
            assert self.printed.wait_for(lambda: len(self.lines) > before, timeout=scaled(30)), \
                "the heartbeat printed no progress line"

    def close(self) -> None:
        self.closed = True
        self.queue.put(None)


class ProgressClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _fields(line: str) -> dict[str, str]:
    assert line.startswith("mutation.py: progress: spend ")
    done, _, total = line.split()[3].partition("/")
    return {"done": done, "total": total} | dict(p.split("=") for p in line.split() if "=" in p)


def test_a_shard_prints_progress_lines_with_a_heartbeat_and_a_last_line_with_done_equal_total(tmp_path):
    out = _area(tmp_path)
    clock = ProgressClock()
    ticker = FakeTicker(clock)
    statuses = {1: "killed", 2: "survived", 3: "timeout", 5: "no tests"}

    def clean(root, tree, tests, junit, *, stop):
        ticker.tick()  # a long setup still prints, with nothing done
        return 7.5, {"tests/unit/test_p.py::test_a": 5.0}

    def runner(root, tree, mutant_id, tests, **kwargs):
        number = int(mutant_id.rpartition("_")[2])
        if number == 3:  # two intervals pass with no mutant finishing
            ticker.tick()
            ticker.tick()
        clock.now += 5.0
        return mutation.MutantRun(statuses[number], None, "")

    mutation.run_shard(tmp_path, out, 0, 5, timing=TIMING, memory=(int(2.5 * GIB), "MemAvailable"),
                       watchdog=mutation.StallWatchdog(tmp_path / "absent", log=lambda line: None),
                       clean=clean, runner=runner, peak_gb=lambda: 1.0, clock=clock, ticker=ticker,
                       progress_log=ticker.log)
    assert 0 < mutation.PROGRESS_INTERVAL <= 300
    assert set(ticker.asked) == {mutation.PROGRESS_INTERVAL}  # the heartbeat waits one interval at a time

    shown = [_fields(line) for line in ticker.lines]
    counts = ("done", "killed", "survived", "timeout", "uncovered")
    # start, setup heartbeat, running; two heartbeats while mutant 3 runs; the last line
    assert [tuple(f[k] for k in counts) for f in shown] == [
        ("0", "0", "0", "0", "0"), ("0", "0", "0", "0", "0"), ("0", "0", "0", "0", "0"),
        ("2", "1", "1", "0", "0"), ("2", "1", "1", "0", "0"), ("4", "1", "1", "1", "1")]
    assert all(f["total"] == "4" for f in shown)
    assert [f["phase"] for f in shown] == ["setup", "setup", "running", "running", "running", "done"]
    assert [f["elapsed"] for f in shown] == [
        "0:00:00", "0:01:00", "0:01:00", "0:02:10", "0:03:10", "0:03:20"]
    assert shown[-1]["done"] == shown[-1]["total"]


def test_a_shard_stopped_before_its_last_mutant_does_not_claim_done(tmp_path):
    """`phase=stopped` is any early end, not only the watchdog's: the last line never says done."""

    def stopped_under_the_mutant(root, tree, mutant_id, tests, *, stop, **kwargs):
        stop.set()  # the shard is stopped under the mutant (what the watchdog does)
        return mutation.MutantRun("aborted", None, "")

    def no_child_process(root, tree, mutant_id, tests, **kwargs):
        # Popen fails with EAGAIN on the last runnable mutant (_4 is a string literal), so the
        # three before it are always scored: `pool.map` hands back results in order, and an error
        # from an earlier mutant would cancel whichever later ones had not started yet
        if mutant_id.endswith("_5"):
            raise BlockingIOError(11, "Resource temporarily unavailable")
        return mutation.MutantRun("killed", None, "")

    def clean_pass_error(root, tree, tests, junit, *, stop):
        raise OSError("the clean pass could not start")

    def clean_ok(root, tree, tests, junit, *, stop):
        return 1.0, {}

    def clean_returns_after_the_stall(root, tree, tests, junit, *, stop):
        # the stall trips as the clean pass finishes: it returns normally, with the shard stopped
        assert stop.wait(30)
        return 1.0, {}

    class TrippedWatchdog(mutation.StallWatchdog):
        def watch(self, sleep, stop=None) -> bool:
            return True  # the stall holds at the first sample

    # checkpoint: (clean pass, mutant runner, error the shard raises, done on the last line, watchdog)
    absent = tmp_path / "absent"
    checkpoints = {
        "stopped by its stop event": (clean_ok, stopped_under_the_mutant, None, "0",
                                      mutation.StallWatchdog),
        "a mutant run raised": (clean_ok, no_child_process, BlockingIOError, "3",
                                mutation.StallWatchdog),
        "the clean pass raised": (clean_pass_error, no_child_process, OSError, "0",
                                  mutation.StallWatchdog),
        "the stall tripped as the clean pass returned": (
            clean_returns_after_the_stall, no_child_process, mutation.ShardStalled, "0", TrippedWatchdog),
    }
    for name, (clean, runner, error, done, watchdog) in checkpoints.items():
        clock = ProgressClock()
        ticker = FakeTicker(clock)
        shard = {"timing": TIMING, "memory": (int(2.5 * GIB), "MemAvailable"),
                 "watchdog": watchdog(absent, log=lambda line: None),
                 "clean": clean, "runner": runner, "peak_gb": lambda: 1.0, "clock": clock,
                 "ticker": ticker, "progress_log": ticker.log}
        out = _area(tmp_path / name.replace(" ", "-"))
        if error is None:
            mutation.run_shard(tmp_path, out, 0, 5, **shard)
        else:
            with pytest.raises(error):
                mutation.run_shard(tmp_path, out, 0, 5, **shard)
        last = _fields(ticker.lines[-1])
        assert (last["phase"], last["done"], last["total"]) == ("stopped", done, "4"), name
        assert ticker.closed, f"{name}: the heartbeat outlived the shard"


# --- the shard's disk (docs/ci.md "The mutation job"): scratch bounded and cleaned, the disk watch ----------------

NO_WATCHDOG = mutation.StallWatchdog(Path("/nonexistent/pressure"), log=lambda line: None)


def _quiet_shard(root: Path, out: Path, count: int, **given):
    """`run_shard` over fakes: three children (8 GiB over a 2 GB child), no clean pass, no memory watchdog."""
    shard = {"timing": TIMING, "memory": (8 * GIB, "MemAvailable"), "watchdog": NO_WATCHDOG,
             "clean": lambda root, tree, tests, junit, *, stop: (1.0, {}), "peak_gb": lambda: 1.0,
             "progress_log": lambda line: None}
    return mutation.run_shard(root, out, 0, count, **{**shard, **given})


def _check_the_scratch_is_outside_the_checkout_and_short_enough_for_a_socket(tmp_path, monkeypatch):
    # build 15's clean pass ran the spend area's covering tests with TMPDIR under `<checkout>/mutation/spend/scratch`:
    # tests that ask whether a workspace is a git work tree found the checkout's repository, and
    # tests that bind a unix socket in their tmp_path got "AF_UNIX path too long". The scratch is a short directory of
    # the system's temporary directory, never under the area directory.
    lane = Path("/data/jenkins-agent/workspace/ralphd/mutation/.lanes/mutation-spend-01/src/mutation/spend")
    monkeypatch.setenv("TMPDIR", "/tmp")
    monkeypatch.setattr(mutation.tempfile, "tempdir", None)
    scratch = mutation.default_scratch(lane)
    assert scratch.parent == Path("/tmp") and lane not in scratch.parents and scratch != lane
    for kind in ("clean", "r-000001"):  # the clean pass's TMPDIR, and a mutant run's
        longest_socket = scratch / kind / "tmp" / "pytest-of-ci" / "pytest-0" / ("test_" + "x" * 31) / "docker.sock"
        assert len(str(longest_socket)) < 108, f"{kind}: a unix socket in a test's tmp_path fits sun_path"
    assert mutation.default_scratch(lane) == scratch and mutation.default_scratch(lane.parent) != scratch

    tmp_path.mkdir()
    out = _area(tmp_path, 6)
    seen = []

    def runner(root_, tree, mutant_id, tests, *, scratch, **kwargs):
        seen.append(scratch)
        return mutation.MutantRun("killed", 1, "", mutation.tree_bytes(scratch))

    _quiet_shard(tmp_path, out, 6, runner=runner)
    assert seen and all(out not in run.parents and mutation.default_scratch(out) in run.parents for run in seen)
    assert not list(out.rglob("scratch")), "the area directory holds no scratch"


def _check_the_disk_watch_looks_at_the_scratchs_file_system_too(tmp_path, monkeypatch):
    looked = []
    (tmp_path / "other").mkdir(parents=True)

    def usage(path):
        looked.append(Path(path))
        return type("U", (), {"free": 100 * GIB if Path(path) == tmp_path else 2 * GIB})()

    monkeypatch.setattr(mutation.shutil, "disk_usage", usage)
    disk = mutation.DiskWatchdog(tmp_path, budget=GIB, floor=5 * GIB, used=lambda: 0, also=tmp_path / "other")
    reason = disk.sample()
    assert tmp_path in looked and any(p != tmp_path for p in looked), "both file systems were measured"
    assert "the free space fell under the floor" in reason, "the scratch's file system, nearly full, stops the shard"


def test_a_shards_scratch_is_bounded_by_its_children_and_gone_when_the_shard_ends(tmp_path, monkeypatch):
    out = _area(tmp_path, 41)  # 40 runnable mutants (one is a string literal) over three children
    root = mutation.default_scratch(out)
    blob, seen, lock = 10_000, [], threading.Lock()

    def runner(root_, tree, mutant_id, tests, *, scratch, **kwargs):
        (scratch / "tmp" / "blob").write_bytes(b"x" * blob)  # what a mutant run's tests leave in their TMPDIR
        with lock:
            seen.append(mutation.tree_bytes(root))
        return mutation.MutantRun("killed", 1, "", mutation.tree_bytes(scratch))

    result = _quiet_shard(tmp_path, out, 41, runner=runner)
    per_run = 4096 * -(-blob // 4096)  # the file's blocks: what the shard's own measure counts
    assert result["max_children"] == 3 and len(seen) == 40
    # what the shard holds is the runs in flight, never the runs it has finished: 40 runs, three children
    assert max(seen) <= 3 * per_run, "a finished run's scratch was left behind"
    assert not root.exists(), "the shard's scratch is gone when it ends"
    assert result["disk"]["peak_run_scratch_bytes"] == per_run
    _check_the_scratch_is_outside_the_checkout_and_short_enough_for_a_socket(tmp_path / "placed", monkeypatch)
    _check_the_disk_watch_looks_at_the_scratchs_file_system_too(tmp_path / "watched", monkeypatch)
    # the plan states the worst case: the prepared tree and every child on a run as big as the biggest seen
    fixed = result["disk"]["fixed_gb"] * GIB
    assert result["disk"]["bound_gb"] == pytest.approx((fixed + 3 * per_run) / GIB, abs=0.0005)
    assert result["measured"]["peak_disk_gb"] >= result["disk"]["bound_gb"] - 0.0005
    per_mutant = len(json.dumps(result["mutants"])) / len(result["mutants"])
    assert per_mutant < 300, f"{per_mutant:.0f} bytes stay per mutant"

    # one run's own cap (RUN_SCRATCH_LIMIT, here 4 KiB): a run that writes past it is a `timeout`, never a kill,
    # whether a look while it runs killed it or it wrote and exited before the next look (an hour away), and
    # whether it wrote to its TMPDIR or only to its output (the log is in its scratch, and counted at its exit).
    # A run that also failed by a full disk is `infrastructure`: the machine's failure is read before the cap.
    to_tmpdir = "open(os.path.join(os.environ['TMPDIR'], 'blob'), 'wb').write(b'x' * {size})"
    to_output = "sys.stdout.write('x' * {size}); sys.stdout.flush()"
    nospace = "print(); print('E   OSError: [Errno 28] No space left on device: ' + os.environ['TMPDIR']); "
    hang = "import threading; threading.Event().wait()"
    checkpoints = {  # how it writes, bytes, what the child does next, the look's interval -> (status, exit status)
        "killed by the look while it runs": (to_tmpdir, 65536, hang, 0.01, ("timeout", None)),
        "exited between two looks, a test failed": (to_tmpdir, 65536, "sys.exit(1)", 3600.0, ("timeout", 1)),
        "exited between two looks, its tests passed": (to_tmpdir, 65536, "sys.exit(0)", 3600.0, ("timeout", 0)),
        "only its output, exited between two looks, a test failed": (to_output, 65536, "sys.exit(1)", 3600.0, ("timeout", 1)),
        "only its output, exited between two looks, its tests passed": (to_output, 65536, "sys.exit(0)", 3600.0, ("timeout", 0)),
        "only its output, killed by the look while it runs": (to_output, 65536, hang, 0.01, ("timeout", None)),
        "over the cap, then failed by a full disk": (to_tmpdir, 65536, nospace + "sys.exit(1)", 3600.0, ("infrastructure", 1)),
        # the full disk is in its log before it goes over the cap: a look every 10 ms may kill it the moment it does
        "over the cap, a full disk, killed by the look": (nospace + "sys.stdout.flush(); " + to_tmpdir, 65536, hang, 0.01,
                                                          ("infrastructure", None)),
        "under the cap, a test failed": (to_tmpdir, 1024, "sys.exit(1)", 3600.0, ("killed", 1)),
        "under the cap, failed by a full disk": (to_tmpdir, 1024, nospace + "sys.exit(1)", 3600.0, ("infrastructure", 1)),
    }
    for name, (how, size, then, poll, expected) in checkpoints.items():
        directory = tmp_path / "runs" / name.replace(" ", "-").replace(",", "")
        code = "import os, sys; " + how.format(size=size) + "; " + then
        run = mutation.run_mutant(tmp_path, tmp_path, "m.x_f__mutmut_1", ["t"], scratch=directory, scratch_limit=4096,
                                  poll=poll, room=lambda path: 100 * GIB,
                                  command=lambda tests, code=code: [sys.executable, "-c", code])
        assert (run.status, run.returncode) == expected, name
        assert run.scratch_bytes >= size, f"{name}: the run's scratch measured {run.scratch_bytes} bytes"
        # the log is left in the run's scratch for the shard's own look as the run ends (the caller removes it)
        assert (directory / "log").stat().st_size >= (size if how == to_output else 0), name


class DiskClock:
    """The disk watch's injected sleep and its fake file system: a sleep moves simulated time on and never
    waits, and the workspace's free space is a function of that time."""

    def __init__(self, free_at) -> None:
        self.now, self.free_at, self.looks = 0.0, free_at, []
        self.gate = threading.Event()  # set once the mutants run: time does not move before

    def sleep(self, seconds: float) -> None:
        self.gate.wait(30)
        self.now += seconds

    def free(self) -> int:
        self.looks.append(self.now)
        return int(self.free_at(self.now) * GIB)


def test_the_disk_watch_stops_the_shard_when_the_room_runs_out_and_says_so(tmp_path, monkeypatch, capsys):
    # checkpoint: (free GiB over simulated seconds, GiB the shard holds from 30 s on) -> what the stop says
    checkpoints = {
        "free space under the floor": (lambda now: 40.0 if now < 45 else 3.0, 0.5, "the free space fell under the floor"),
        "more than its plan's peak": (lambda now: 40.0, 9.0, "the shard holds more than its plan's peak"),
    }
    for name, (free_at, holds, why) in checkpoints.items():
        out = _area(tmp_path / name.replace(" ", "-"))
        clock = DiskClock(free_at)
        disk = mutation.DiskWatchdog(out, budget=4 * GIB, floor=5 * GIB, interval=mutation.DISK_INTERVAL,
                                     free=clock.free,
                                     used=lambda clock=clock, holds=holds: int((holds if clock.now >= 30 else 0.5) * GIB))
        started = []

        def blocks_until_stopped(root, tree, mutant_id, tests, *, stop, started=started, clock=clock, **kwargs):
            started.append(mutant_id)
            clock.gate.set()
            stop.wait(30)  # returns the moment the disk watch stops the shard
            return mutation.MutantRun("aborted", None, "")

        with pytest.raises(mutation.DiskBudgetExceeded) as stopped:
            _quiet_shard(tmp_path, out, 5, runner=blocks_until_stopped, disk=disk, disk_sleep=clock.sleep)
        line = str(stopped.value)
        assert mutation.DISK_BUDGET_MARKER in line and why in line, name
        assert "floor 5.00 GiB" in line and "budget 4.00 GiB" in line and "free " in line, line
        assert not (mutation.default_scratch(out)).exists(), f"{name}: the stopped shard's scratch is gone"
        assert started, f"{name}: the mutants were running when the watch stopped them"
        assert 0 < mutation.DISK_INTERVAL <= mutation.PROGRESS_INTERVAL
        gaps = {round(b - a, 6) for a, b in zip(clock.looks, clock.looks[1:])}
        assert gaps <= {mutation.DISK_INTERVAL, 0.0}, f"{name}: the disk was looked at every {gaps} s"

    # not enough room before the first test: no clean pass, no mutant, the same stop
    out = _area(tmp_path / "at-the-start")
    called = []
    disk = mutation.DiskWatchdog(out, budget=4 * GIB, floor=5 * GIB, interval=15.0,
                                 free=lambda: 8 * GIB, used=lambda: 0)
    with pytest.raises(mutation.DiskBudgetExceeded) as stopped:
        _quiet_shard(tmp_path, out, 5, disk=disk, clean=lambda *a, **k: called.append("clean") or (1.0, {}),
                     runner=lambda *a, **k: called.append("run") or mutation.MutantRun("killed", 1, ""))
    assert not called and "before the shard starts" in str(stopped.value)

    # a breach only the look at a run's end sees: each run writes 192 KiB against an 8 KiB budget and ends long
    # before the watch thread's next look (an hour away). The shard stops there and scores none of those runs.
    out = _area(tmp_path / "between-looks")
    looks = []
    disk = mutation.DiskWatchdog(out, budget=8192, floor=0, interval=3600.0,
                                 free=lambda: looks.append(1) or 40 * GIB,
                                 used=lambda: mutation.tree_bytes(mutation.default_scratch(out)))

    def writes_past_the_budget(root, tree, mutant_id, tests, *, scratch, **kwargs):
        (scratch / "tmp" / "blob").write_bytes(b"x" * 196608)
        return mutation.MutantRun("killed", 1, "", mutation.tree_bytes(scratch))

    lines = []
    with pytest.raises(mutation.DiskBudgetExceeded) as stopped:
        _quiet_shard(tmp_path, out, 5, runner=writes_past_the_budget, disk=disk, progress_log=lines.append)
    assert "the shard holds more than its plan's peak" in str(stopped.value) and "budget 0.00 GiB" in str(stopped.value)
    last = _fields(lines[-1])
    assert (last["phase"], last["done"], last["killed"]) == ("stopped", "0", "0"), "a run that broke the budget was scored"
    assert not (mutation.default_scratch(out)).exists()
    assert len(looks) >= 3, "the start, the watch thread's first look and a look at a run's end"

    # the same through the command: one line with the marker, the infrastructure status, no result file. The
    # second writer is a real mutant run whose child writes 192 KiB only to its output and exits before the run's
    # own look (an hour away): its log, in its scratch, is what breaks the budget at the look at the run's end.
    real_run = mutation.run_mutant

    def writes_only_its_output(root, tree, mutant_id, tests, *, command, **kwargs):
        return real_run(root, tree, mutant_id, tests, poll=3600.0, room=lambda path: 100 * GIB, **kwargs,
                        command=lambda t: [sys.executable, "-c", "import sys; sys.stdout.write('x' * 196608); sys.exit(1)"])

    for name, writer in {"tmpdir": writes_past_the_budget, "output": writes_only_its_output}.items():
        out = _area(tmp_path / f"between-looks-command-{name}")
        fixed = mutation.tree_bytes(out)
        monkeypatch.setattr(mutation, "area_timing", lambda *a, fixed=fixed: TIMING._replace(peak_disk_gb=(fixed + 65536) / GIB))
        monkeypatch.setattr(mutation, "shard_memory", lambda: (8 * GIB, "MemAvailable"))
        monkeypatch.setattr(mutation, "clean_pass", lambda root, tree, tests, junit, *, stop, **k: (1.0, {}))
        monkeypatch.setattr(mutation, "run_mutant", writer)
        result = tmp_path / f"between-looks-result-{name}.json"
        code = mutation.main(["shard", "--root", str(REPO), "--out", str(out), "--start", "0", "--count", "5",
                              "--result", str(result)])
        captured = capsys.readouterr()
        assert code == mutation.INFRASTRUCTURE_EXIT, name
        stop_lines = [line for line in captured.err.splitlines() if mutation.DISK_BUDGET_MARKER in line]
        assert len(stop_lines) == 1 and "the shard holds more than its plan's peak" in stop_lines[0], (name, captured.err)
        assert "killed=0" in [line for line in captured.out.splitlines() if "phase=stopped" in line][-1], name
        assert not result.exists() and not (mutation.default_scratch(out)).exists(), name
    monkeypatch.setattr(mutation, "run_mutant", real_run)

    # the command: one stderr line with the marker, no result file, the infrastructure status (not 2, not a test's)
    out = _area(tmp_path / "command")
    free = iter([40 * GIB, 40 * GIB])
    usage = lambda path: type("U", (), {"free": next(free, 1 * GIB)})()  # free space shrinks after two looks
    monkeypatch.setattr(mutation.shutil, "disk_usage", usage)
    monkeypatch.setattr(mutation, "DISK_INTERVAL", 0.0)
    monkeypatch.setattr(mutation, "shard_memory", lambda: (8 * GIB, "MemAvailable"))
    monkeypatch.setattr(mutation, "clean_pass", lambda root, tree, tests, junit, *, stop, **k: (1.0, {}))
    monkeypatch.setattr(mutation, "run_mutant", lambda root, tree, mutant_id, tests, *, stop, **kw: (
        stop.wait(30), mutation.MutantRun("aborted", None, ""))[1])
    result = tmp_path / "result.json"
    code = mutation.main(["shard", "--root", str(REPO), "--out", str(out), "--start", "0", "--count", "5",
                          "--result", str(result)])
    err = capsys.readouterr().err
    assert code == mutation.INFRASTRUCTURE_EXIT not in (0, 1, 2)
    stop_lines = [line for line in err.splitlines() if mutation.DISK_BUDGET_MARKER in line]
    assert len(stop_lines) == 1 and stop_lines[0].startswith(mutation.INFRASTRUCTURE_MARKER), err
    assert not result.exists()


def test_the_clean_pass_keeps_no_finished_tests_tmp_dir_and_writes_its_own_under_the_scratch(tmp_path, monkeypatch):
    seen = {}

    def fake_run_until(argv, *, env, **kwargs):
        seen.update(argv=list(argv), tmpdir=env["TMPDIR"], discards=env.get("PYTHONDONTWRITEBYTECODE"))
        return 0, False

    monkeypatch.setattr(mutation, "_run_until", fake_run_until)
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")  # the shard step's own: its children must not inherit it
    junit = tmp_path / "junit.xml"
    junit.write_text("<testsuite><testcase classname='tests.unit.test_x' name='test_a' time='0.5'/></testsuite>")
    mutation.clean_pass(tmp_path, tmp_path, ["tests/unit/test_x.py::test_a"], junit, scratch=tmp_path / "scratch" / "clean")
    assert ["-o", "tmp_path_retention_policy=failed"] == seen["argv"][10:12]
    assert ["-p", mutation.EVIDENCE_PLUGIN] == seen["argv"][8:10]
    assert seen["tmpdir"] == str(tmp_path / "scratch" / "clean" / "tmp")
    assert seen["discards"] is None
    assert mutation.keep_bytecode({"PYTHONDONTWRITEBYTECODE": "1", "A": "b"}) == {"A": "b"}

    # The tree holds every mutant of an area's files in one source (31 MB for the hub's `ui_server.py`), and
    # build 32's hub shards stopped at the clean pass because each `ralphctl` a test started compiled it again
    # (about 80 s on a fast machine) with the shard step's PYTHONDONTWRITEBYTECODE=1 in force. The clean pass's
    # `warm` compiles the tree's sources once, before any test runs, into the tree's own `__pycache__`.
    seen.clear()
    monkeypatch.setattr(mutation, "warm_bytecode", lambda *a, **k: seen.setdefault("warmed", True) and False)
    mutation.clean_pass(tmp_path, tmp_path, ["tests/unit/test_x.py::test_a"], junit, warm=True,
                        scratch=tmp_path / "scratch" / "warm")
    assert seen["warmed"] is True

    # The clean pass and every mutant run import the package from the shard's tree (PYTHONPATH at its `src`),
    # and the package then finds its checkout in that tree, as it does next to the repository's `src`: build
    # 30's install shards stopped at the clean pass because it did not (no skills source, no job image to
    # derive, an unknowable staleness verdict, `ralphd:dev` as the run image). The real clean pass and the
    # real mutant run start a probe (plain python, no pytest) that asks the product itself, with docker faked
    # to hold every image; the tree is complete_tree's own, with a marked copy of an area file standing in for
    # a mutant, and the tree adds only CHECKOUT_DATA, which holds no area's source.
    monkeypatch.undo()
    pkg = tmp_path / "warm" / "src" / "pkg"
    pkg.mkdir(parents=True)
    (pkg / "mod.py").write_text("X = 1\n")
    assert mutation.warm_bytecode(tmp_path / "warm") is False
    assert Path(importlib.util.cache_from_source(str(pkg / "mod.py"))).is_file()
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    for name in list(os.environ):
        if name.startswith(("COVERAGE", "COV_CORE", "PYTHONPATH", "MUTANT_UNDER_TEST", "PYTEST", "RALPHD_IMAGE")):
            monkeypatch.delenv(name)
    tree = tmp_path / "shard" / "mutants"
    mutation.complete_tree(REPO, tree)
    marked = tree / "src" / "ralphd" / "cli" / "image.py"
    marked.write_text(marked.read_text() + "\n# a mutated copy\n")
    mutation.complete_tree(REPO, tree)
    assert marked.read_text().endswith("# a mutated copy\n"), "complete_tree never replaces a mutated copy"
    seen_by = {}
    for how in ("clean", "mutant"):
        answer = tmp_path / f"{how}.json"

        def probe(tests, answer=answer):
            return [sys.executable, "-c", _CHECKOUT_PROBE, str(answer)]

        if how == "clean":
            junit.write_text("<testsuite><testcase classname='probe' name='probe' time='0.1'/></testsuite>")
            mutation.clean_pass(REPO, tree, ["probe"], junit, command=probe, scratch=tmp_path / "scratch" / how)
        else:
            run = mutation.run_mutant(REPO, tree, "ralphd.cli.image.x_source_root__mutmut_1", ["probe"],
                                      command=probe, scratch=tmp_path / "scratch" / how)
            assert run.status == "survived", run.output  # the probe exited 0
        seen_by[how] = json.loads(answer.read_text())
    assert seen_by["clean"] == seen_by["mutant"]
    seen = seen_by["clean"]
    root = str(tree.resolve())
    assert Path(seen["package"]).resolve().is_relative_to(tree.resolve())
    assert seen["keeps_bytecode"] is True
    assert seen["source_root"] == root
    assert seen["skills"] == str(tree.resolve() / "skills" / "ralphd")
    assert seen["inputs"] == "checkout" and seen["buildable"] is True
    assert seen["derived_from"] == root
    assert seen["hash"][0] == root and seen["hash"][1]
    assert seen["staleness"] == "fresh"
    # `llm test`'s own resolver: the content-hashed image of this checkout (cached, never built), not ralphd:dev
    assert seen["run_image"]["source"] == "cached" and seen["run_image"]["hash"] == seen["hash"][1]
    assert seen["llm_test_image"] == seen["run_image"]["image"] != "ralphd:dev"
    sources = {f for area in ("judges", "spend", "hub", "install", "container", "distributed")
               for f in mutation.area_files(REPO, area)}
    for name in mutation.CHECKOUT_DATA:
        assert (tree / name).exists() == (REPO / name).exists(), name
        copied = [p.relative_to(tree).as_posix() for p in [tree / name, *(tree / name).rglob("*")] if p.is_file()]
        assert not sources.intersection(copied), f"{name} holds an area's source"


# The probe: what the package imported from the shard tree resolves, through the product's own functions.
# `image_exists` (a `docker image inspect`) is faked to hold every image, so nothing is built or asked of docker.
_CHECKOUT_PROBE = """
import argparse, json, sys
import ralphd
from ralphd.cli import image, main
main.image_exists = lambda ref: True
root, source_hash = main.current_source_hash()
supply = image.find_inputs()
resolved = main.resolve_job_image(None)
json.dump({"package": ralphd.__file__, "keeps_bytecode": not sys.dont_write_bytecode,
           "source_root": str(image.source_root()),
           "skills": str(main._skills_install_source_dir()), "inputs": supply.kind,
           "buildable": supply.buildable, "derived_from": str(image.derive(supply.root, "ubuntu:24.04").root),
           "hash": [str(root), source_hash],
           "staleness": main.image_staleness(resolved["image"], source_hash=source_hash, present=True)["staleness"],
           "run_image": {"image": resolved["image"], "source": resolved["imageSource"], "hash": resolved["imageHash"]},
           "llm_test_image": main._llm_test_image(argparse.Namespace(image=None), {}, {})},
          open(sys.argv[1], "w"))
"""


# A fake mutant run: its tests write their scratch into TMPDIR, then, by the active mutant's number, fail by
# an assertion (a kill), fail because the scratch write itself hit an environment error, or pass.
_FAKE_RUN = """
import errno, os, sys
n = int(os.environ["MUTANT_UNDER_TEST"].rpartition("_")[2])
how = {how!r}.get(n, "pass")
with open(os.path.join(os.environ["TMPDIR"], "state.json"), "w") as f:
    f.write("x" * 4096)
if how == "assert":
    print("E   AssertionError: the message says No space left on device"); sys.exit(1)
if how == "native":  # a program the test ran (dd, tar, git) could not write: its own words, no number
    print("----------------------------- Captured stderr call -----------------------------")
    print("dd: error writing '/dev/full': " + os.strerror(errno.ENOSPC)); sys.exit(1)
if how == "quote":  # the mutant changed a message the test compares: the diff quotes the errno, a kill
    print("E         - all good"); print("E         + OSError: [Errno 28] " + os.strerror(errno.ENOSPC)); sys.exit(1)
if how == "missing":  # the mutant broke a path: its own OSError is a kill
    print("E   FileNotFoundError: [Errno 2] No such file or directory: 'state.jsno'"); sys.exit(1)
if how.startswith("errno"):
    _, number, code = how.split(":")
    try:
        raise OSError(int(number), os.strerror(int(number)), "state.json")  # the scratch write failed
    except OSError as exc:
        print(f"E   OSError: {{exc}}"); sys.exit(int(code))
"""


def _fake_run(how: dict[int, str]):
    return lambda tests: [sys.executable, "-c", _FAKE_RUN.format(how=how)]


def test_a_run_that_failed_only_by_an_environment_error_is_infrastructure_and_never_scored(tmp_path, capsys):
    import errno

    asserts = ("E   AssertionError: the message says No space left on device\n"
               "FAILED tests/unit/test_x.py::test_x - AssertionError\n")
    full = ("E   OSError: [Errno 28] No space left on device: '/tmp/pytest-of-agent/pytest-3/test_x0/state.json'\n"
            "FAILED tests/unit/test_x.py::test_x - OSError: [Errno 28] No space left on device\n")
    plenty, none_left = (lambda path: 100 * GIB), (lambda path: 10 * 2**20)
    checkpoints = {  # what the failing run printed, its exit status, the disk it left -> the status it gets
        "a test that hit ENOSPC": (full, 1, plenty, "infrastructure"),
        "ENOSPC in a run pytest interrupted (exit 2)": (full, 2, plenty, "infrastructure"),
        "ENOSPC in a run that passed": (full, 0, plenty, "survived"),
        "an assertion that only quotes the words": (asserts, 1, plenty, "killed"),
        "a failed run with no words, on a disk left full": ("F\n", 1, none_left, "infrastructure"),
        "a failed run with no words, on a disk with room": ("F\n", 1, plenty, "killed"),
        "a passed run on a disk left full": (".\n", 0, none_left, "survived"),
    }
    # A program's own diagnostic carries the errno's words and no number: the machine's. A test's assertion that
    # only quotes the words (its message, its diff, its source line, a fake OSError with words of its own) is not.
    nospace, eio = os.strerror(errno.ENOSPC), os.strerror(errno.EIO)
    report = "=================== FAILURES ===================\n______________ test_x ______________\n\n"
    native = {
        "dd's diagnostic in pytest's captured stderr": f"----- Captured stderr call -----\ndd: error writing '/dev/full': {nospace}\n",
        "tar's diagnostic": f"tar: state.tar: Cannot write: {nospace}\n",
        "dd's diagnostic in the tmp_path of a test named for an assertion":
            f"dd: error writing '/tmp/pytest-of-agent/pytest-0/test_assert_the_context0/ctx.tar': {nospace}\n",
        "the shell's diagnostic of a quota": f"/bin/sh: 1: cannot create /tmp/x: {os.strerror(errno.EDQUOT)}\n",
        "git's diagnostic of a failed disk": f"fatal: unable to write new index file: {eio}\n",
        "an exception that carries a program's diagnostic": f"E   RuntimeError: git commit failed: error: x: {nospace}\n",
        "a coloured OSError": f"\x1b[31mE   OSError: [Errno 28] {nospace}\x1b[0m\n",
        "an OSError a test raised, in pytest's report": (
            f"{report}>       write()\nE       OSError: [Errno 28] {nospace}\n\nt.py:3: OSError\n"),
        "dd's diagnostic captured after an assertion's report": (
            f"{report}>       assert rc == 0, 'dd failed'\nE       AssertionError: dd failed\n"
            f"------- Captured stderr call -------\ndd: error writing '/dev/full': {nospace}\n"),
        "a program's diagnostic after the report ends": (
            f"{report}E       AssertionError: x\n==== short test summary info ====\n"
            f"FAILED t.py::test_x - AssertionError: x\n1 failed in 0.10s\ntar: state.tar: Cannot write: {nospace}\n"),
        "a program's diagnostic after pytest's final count, past a summary message quoting one": (
            f"{report}E       AssertionError: log:\n==== short test summary info ====\n"
            f"FAILED t.py::test_x - AssertionError: log:\n1 failed in 0.1s\n1 failed in 0.12s\n"
            f"dd: error writing '/dev/full': {nospace}\n"),
    }
    quoted = {
        "an assertion message quoting dd": f"E   AssertionError: dd: error writing 'x': {nospace}\n",
        "an assertion diff quoting the errno": f"E         - all good\nE         + OSError: [Errno 28] {nospace}\n",
        "pytest's source line": f'>       assert run() == "dd: x: {nospace}"\n',
        "pytest's comparison": f"E     assert '{nospace}' in ''\n",
        "pytest's where line": f"E      +  where 'dd: x: {nospace}' = f()\n",
        "the summary of an assertion": f"FAILED t.py::test_x - AssertionError: x: {nospace}\n",
        "a fake OSError with words of its own": "E   OSError: [Errno 5] input/output error\n",
        "a source line that holds the words in a string": f'        msg = "x: {nospace}"\n',
        # pytest's own report, as it prints it: only an E block's first line names what the test raised
        "a multi-line assertion message quoting an OSError": (
            f"{report}>       assert False, 'transcript:\\n' + rendered\nE       AssertionError: transcript:\n"
            f"E         step 1 ok\nE         OSError: [Errno 5] {eio}\nE       assert False\n\nt.py:5: AssertionError\n"),
        "a traceback source line holding the numbered words": (
            f'{report}        got = "OSError: [Errno 28] {nospace}"\n>       assert got == ""\n'
            "E       AssertionError: assert 'OSEr...' == ''\n"),
        "pytest.fail's later lines": (
            f"{report}>       pytest.fail(log)\nE       Failed: log was:\nE       OSError: [Errno 30] "
            f"{os.strerror(errno.EROFS)}\n"),
        "an exception message's later lines": (
            f"{report}>       run()\nE       RuntimeError: tool said:\nE       OSError: [Errno 5] {eio}\n"),
        "the later lines of a summary entry's message, as pytest prints them on CI": (
            f"{report}E       AssertionError: transcript:\n==== short test summary info ====\n"
            f"FAILED t.py::test_x - AssertionError: transcript:\n  step 1 ok\n  OSError: [Errno 5] {eio}\n"
            f"FAILED t.py::test_y - Failed: log was:\nOSError: [Errno 28] {nospace}\n2 failed in 0.1s\n"),
        "a summary entry's message quoting an indented entry, as pytest prints it on CI": (
            f"{report}E       AssertionError: aggregated report differs:\n==== short test summary info ====\n"
            f"FAILED t.py::test_x - AssertionError: aggregated report differs:\n  summary:\n"
            f"      FAILED test_archive.py::test_backup - OSError: [Errno 5] {eio}\nassert 'x' == ''\n1 failed in 0.1s\n"),
        "a summary entry's message whose later lines read as an entry, a header and a final count": (
            f"{report}E       RuntimeError: tool said:\n==== short test summary info ====\n"
            f"FAILED t.py::test_x - RuntimeError: tool said:\nERROR t.py::t - OSError: [Errno 28] {nospace}\n"
            f"____ test_y ____\nE   OSError: [Errno 30] {os.strerror(errno.EROFS)}\n==== warnings summary ====\n"
            f"1 failed in 0.1s\ntar: state.tar: Cannot write: {nospace}\n1 failed in 0.12s\n"),
        "the source line under a long test's one-underscore header": (
            f"=== FAILURES ===\n_ test_{'x' * 90} _\n\n"
            f'        got = "OSError: [Errno 28] {nospace}"\n>       assert got == ""\n'),
        "a diff's context line": (
            f"{report}E       AssertionError: assert 'a\\nOS...' == 'b\\nOS...'\nE         \n"
            f"E           OSError: [Errno 28] {nospace}\nE         - b\nE         + a\n"),
    }
    for name, text in native.items():
        checkpoints[name] = (text, 1, plenty, "infrastructure")
        checkpoints[name + ", exit 2"] = (text, 2, plenty, "infrastructure")
    for name, text in quoted.items():
        checkpoints[name] = (text, 1, plenty, "killed")
    for number in (errno.EIO, errno.EDQUOT, errno.EROFS, errno.ENFILE):
        for code in (1, 2, 3, 4):
            checkpoints[f"[Errno {number}], exit {code}"] = (f"E   OSError: [Errno {number}] {os.strerror(number)}\n",
                                                            code, plenty, "infrastructure")
    for name, (text, code, room, status) in checkpoints.items():
        run = mutation.run_mutant(tmp_path, tmp_path, "m.x_f__mutmut_1", ["t"], command=_print_and_exit(text, code),
                                  room=room)
        assert run.status == status, name

    # in the shard, through real runs that write scratch: the environment failures are left out of the score
    # and reported, never a kill and never a survivor; a mutant's own OSError (a broken path) stays a kill
    out = _area(tmp_path, 10)
    how = {1: "assert", 2: f"errno:{errno.EIO}:1", 3: "pass", 5: f"errno:{errno.ENOSPC}:2",
           6: f"errno:{errno.ENOSPC}:1", 7: "missing", 8: f"errno:{errno.EIO}:3", 9: "native", 10: "quote"}
    def runner(*args, command, **kwargs):  # the shard's own pytest command is replaced by the fake run
        return mutation.run_mutant(*args, command=_fake_run(how), room=plenty, **kwargs)

    result = _quiet_shard(tmp_path, out, 10, runner=runner)
    outcomes = {m["id"].rpartition("_")[2]: m["outcome"] for m in result["mutants"]}
    assert outcomes == {"1": "killed", "2": "suspicious", "3": "survived", "4": "string-literal",
                        "5": "suspicious", "6": "suspicious", "7": "killed", "8": "suspicious",
                        "9": "suspicious", "10": "killed"}
    assert result["infrastructure"] == [f"ralphd.engine.pricing.x_cost__mutmut_{i}" for i in (2, 5, 6, 8, 9)]
    merged = mutation.merge_results([result])
    assert (merged["n"], merged["killed"], merged["survived"], merged["suspicious"]) == (4, 3, 1, 5)
    printed = capsys.readouterr().out
    assert printed.count("mutation.py: infrastructure:") == 5
    assert "(input/output error)" in printed and "(no space left on device)" in printed
    assert not (mutation.default_scratch(out)).exists() or not any((mutation.default_scratch(out)).rglob("state.json"))


def test_the_disk_filling_under_the_shard_is_infrastructure_not_a_traceback(tmp_path, monkeypatch, capsys):
    import errno

    out = _area(tmp_path)
    monkeypatch.setattr(mutation, "shard_memory", lambda: (8 * GIB, "MemAvailable"))
    monkeypatch.setattr(mutation, "clean_pass", lambda root, tree, tests, junit, *, stop, **k: (1.0, {}))
    monkeypatch.setattr(mutation, "run_mutant", lambda *a, **k: mutation.MutantRun("killed", 1, ""))
    result = tmp_path / "shards" / "result.json"
    real_write = Path.write_text

    def write_text(self, *args, **kwargs):
        if self == result:  # the small result is what finds the disk full
            raise OSError(errno.ENOSPC, "No space left on device", str(self))
        return real_write(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", write_text)
    args = ["shard", "--root", str(REPO), "--out", str(out), "--start", "0", "--count", "5", "--result", str(result)]
    assert mutation.main(args) == mutation.INFRASTRUCTURE_EXIT
    err = capsys.readouterr().err
    assert mutation.INFRASTRUCTURE_MARKER + ": no space left on device" in err and "Traceback" not in err
    assert not (mutation.default_scratch(out)).exists()

    # the same in the clean pass: a suite that failed by running out of room is not "not clean"
    junit = tmp_path / "junit.xml"
    junit.write_text('<testsuite><testcase name="t"><failure message="OSError: [Errno 28] No space left on device">'
                     "</failure></testcase></testsuite>")
    monkeypatch.undo()
    # what the failed case raised is the evidence file's (the exception's errno), not the words of its junit
    with pytest.raises(mutation.CleanPassFailed):
        mutation.clean_pass(tmp_path, tmp_path, ["t"], junit, command=_print_and_exit("", 1), room=lambda path: 100 * GIB)
    typed = json.dumps({"node": "t", "when": "call", "exceptions": [
        {"type": "builtins.OSError", "errno": errno.ENOSPC, "strerror": os.strerror(errno.ENOSPC)}]}) + "\n"
    with pytest.raises(OSError) as full:
        mutation.clean_pass(tmp_path, tmp_path, ["t"], junit, command=_print_and_exit("", 1, evidence=typed),
                            room=lambda path: 100 * GIB)
    assert full.value.errno == errno.ENOSPC


def test_a_clean_pass_that_died_of_a_full_disk_before_its_junit_is_infrastructure(tmp_path, monkeypatch, capsys):
    """The child's ENOSPC while it writes its junit leaves no junit: what it printed (kept by the shard in
    memory, not in a file on the full disk) is the evidence, and the shard exits with the infrastructure
    status, never with 2 (a refused request, which the mutation Jenkinsfile does not retry)."""
    import errno

    junit_error = ("INTERNALERROR> OSError: [Errno 28] No space left on device: '/w/junit.xml'\n")
    words = os.strerror(errno.ENOSPC)
    native = f"dd: error writing '/dev/full': {words}\n"  # what a program prints: the errno's words, no number
    plenty = lambda path: 100 * GIB
    junit = tmp_path / "none" / "junit.xml"  # never written
    cases = {  # what the child printed, its exit status, the room it left -> the errno raised (None: not clean)
        "ENOSPC writing the junit, exit 3": (junit_error, 3, plenty, errno.ENOSPC),
        "ENOSPC writing the junit, exit 2": (junit_error, 2, plenty, errno.ENOSPC),
        "EIO, exit 1": ("E   OSError: [Errno 5] Input/output error\n", 1, plenty, errno.EIO),
        "no words, a disk left full": ("", 2, lambda path: 0, errno.ENOSPC),
        "a suite that is not clean": ("E   assert 1 == 2\n", 1, plenty, None),
        "dd's own ENOSPC, no number, exit 1": (native, 1, plenty, errno.ENOSPC),
        "dd's own ENOSPC, no number, exit 2": (native, 2, plenty, errno.ENOSPC),
        "an assertion quoting dd's words": (f"E   AssertionError: {native}", 1, plenty, None),
        "an assertion diff quoting the errno": (f"E         + OSError: [Errno 28] {words}\n", 1, plenty, None),
    }
    for name, (text, code, room, expected) in cases.items():
        with pytest.raises(OSError if expected else mutation.GenerateError) as raised:
            mutation.clean_pass(tmp_path, tmp_path, ["t"], junit, command=_print_and_exit(text, code), room=room)
        assert expected is None or raised.value.errno == expected, name
    # the console still shows the child's output
    assert junit_error.strip() in capsys.readouterr().out

    # the shard command: the infrastructure status and line, no traceback, no result
    out = _area(tmp_path)
    monkeypatch.setattr(mutation, "shard_memory", lambda: (8 * GIB, "MemAvailable"))
    real_clean_pass = mutation.clean_pass
    monkeypatch.setattr(mutation, "clean_pass", functools.partial(
        real_clean_pass, command=_print_and_exit(junit_error, 3), room=plenty))
    result = tmp_path / "shards" / "result.json"
    args = ["shard", "--root", str(REPO), "--out", str(out), "--start", "0", "--count", "5", "--result", str(result)]
    status = mutation.main(args)
    err = capsys.readouterr().err
    assert status == mutation.INFRASTRUCTURE_EXIT != 2, err
    assert mutation.INFRASTRUCTURE_MARKER + ": no space left on device" in err and "No space left on device" in err
    assert "Traceback" not in err and not result.exists()
    monkeypatch.setattr(mutation, "clean_pass", functools.partial(
        real_clean_pass, command=_print_and_exit(native, 1), room=plenty))
    status = mutation.main(args)
    err = capsys.readouterr().err
    assert status == mutation.INFRASTRUCTURE_EXIT != 2, err
    assert mutation.INFRASTRUCTURE_MARKER + ": no space left on device" in err and "Traceback" not in err
    # what the failed cases raised decides, not the words they quote (the evidence file of the clean pass's pytest plugin)
    check_the_clean_pass_decides_from_the_exceptions_a_failure_raised_never_from_the_words_it_quotes(tmp_path / "typed", monkeypatch)
    check_a_clean_pass_that_ran_pytest_does_not_read_its_failure_reports_as_the_machines(tmp_path / "reports")


def test_a_planned_shards_clean_pass_runs_every_test_any_of_its_runnable_mutants_runs(tmp_path):
    """The planner charges a shard the seconds of its own covering tests (`plan`, `pack_own_shards`); the
    clean pass that shard then runs is that same set, and it holds every test a mutant of the shard runs."""
    caps, ledger, odd = "ralphd.engine.pricing.x_cap", "ralphd.engine.ledger.x_post", "ralphd.engine.ledger.x_odd"
    tests = {caps: ["tests/unit/test_caps.py::test_a", "tests/unit/test_shared.py::test_s"],
             ledger: ["tests/unit/test_ledger.py::test_c", "tests/unit/test_shared.py::test_s"],
             odd: ["tests/unit/test_ledger.py::test_d"]}
    seconds = {"tests/unit/test_caps.py::test_a": 40.0, "tests/unit/test_shared.py::test_s": 10.0,
               "tests/unit/test_ledger.py::test_c": 30.0, "tests/unit/test_ledger.py::test_d": 20.0}
    mutants = [{"id": f"{caps}__mutmut_{i}", "file": "a.py", "line": i, "string_literal": i == 2} for i in range(1, 5)]
    mutants += [{"id": f"{ledger}__mutmut_{i}", "file": "b.py", "line": i} for i in range(1, 4)]
    mutants += [{"id": f"{odd}__mutmut_1", "file": "b.py", "line": 9},
                {"id": "ralphd.engine.ledger.x_never__mutmut_1", "file": "b.py", "line": 12}]  # no test covers it
    out = tmp_path / "area"
    (out / "mutants").mkdir(parents=True)
    (out / "manifest.json").write_text(json.dumps({"area": "spend", "mutants": mutants}))
    stats = {"tests_by_mangled_function_name": tests, "duration_by_test": seconds, "stats_time": 100.0}
    (out / "mutants" / "mutmut-stats.json").write_text(json.dumps(stats))

    planned = mutation.pack_own_shards(mutants, stats, 100.0, 10 * 60)
    assert len(planned) >= 2, planned
    for shard in planned:
        cleaned, ran = [], set()

        def clean(root, tree, covering, junit, *, stop, cleaned=cleaned):
            cleaned.extend(covering)
            return 1.0, {t: seconds[t] for t in covering}

        def runner(root, tree, mutant_id, mutant_tests, ran=ran, **kwargs):
            ran.update(mutant_tests)
            return mutation.MutantRun("killed", 1, "")

        result = mutation.run_shard(tmp_path, out, shard["start"], shard["count"], timing=TIMING,
                                    memory=(8 * GIB, "MemAvailable"),
                                    watchdog=mutation.StallWatchdog(tmp_path / "absent", log=lambda line: None),
                                    clean=clean, runner=runner, peak_gb=lambda: 0.5, progress_log=lambda line: None)
        assert ran and ran <= set(cleaned), (shard, ran, cleaned)
        own = {t for m in mutants[shard["start"]:shard["start"] + shard["count"]]
               if not m.get("string_literal") for t in tests.get(m["id"].rpartition("__mutmut_")[0], [])}
        assert set(cleaned) == own == ran, "the clean pass is exactly the shard's own covering tests"
        assert shard["setup_seconds"] == round(mutation.setup_estimate(sum(seconds[t] for t in cleaned)), 1), \
                "what the planner charged"
        assert shard["covering_tests"] == len(cleaned)
        assert shard["runnable"] == sum(1 for m in result["mutants"] if m["outcome"] == "killed")


def _plugin():
    import importlib.util

    spec = importlib.util.spec_from_file_location("ralphd_failure_evidence", mutation.PLUGIN_DIR / "ralphd_failure_evidence.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _failure_of(plugin, exc: BaseException, monkeypatch, path: Path, nodeid: str = "tests/unit/test_x.py::test_a") -> None:
    from types import SimpleNamespace

    monkeypatch.setenv(mutation.EVIDENCE_ENV, str(path))
    report = SimpleNamespace(nodeid=nodeid, when="call")
    plugin.pytest_exception_interact(None, SimpleNamespace(excinfo=SimpleNamespace(value=exc)), report)


def _chained(outer: BaseException, cause: BaseException | None = None, context: BaseException | None = None):
    outer.__cause__, outer.__context__ = cause, context
    return outer


def check_the_clean_pass_decides_from_the_exceptions_a_failure_raised_never_from_the_words_it_quotes(tmp_path, monkeypatch):
    """The evidence file records each failure's exception by type and errno before pytest renders it, and the clean pass
    reads the machine's failure from it: an OSError with an errno of ENVIRONMENT_ERRNOS and the C library's own words,
    among the exception, its cause, its context or an exception group's members. What a failed test's message, report
    or assertion quotes (any rendering of those words, one line or many) is not evidence."""
    import errno

    tmp_path.mkdir()
    plugin = _plugin()
    words = {number: os.strerror(number) for number in mutation.ENVIRONMENT_ERRNOS}
    machine = {number: OSError(number, text, "state.json") for number, text in words.items()}
    quote = "OSError: [Errno 5] " + words[errno.EIO]

    class ManifestMismatch(AssertionError):
        pass

    class SnapshotPublishError(Exception):  # an error of a test's own with an optional field named like a group's
        def __init__(self, message, exceptions=None):
            super().__init__(message)
            self.exceptions = exceptions

    class Unreadable(Exception):
        @property
        def exceptions(self):
            raise RuntimeError("not a group")

    cases = {  # what the failure raised -> the errno the clean pass reads from it (None: a test's failure)
        "an error with an `exceptions=None` field caused by the machine's ENOSPC": (
            _chained(SnapshotPublishError("publish failed"), machine[errno.ENOSPC]), errno.ENOSPC),
        "an error whose `exceptions` field is words, raised while handling the machine's EIO": (
            _chained(SnapshotPublishError("publish failed", ["disk", "full"]), context=machine[errno.EIO]), errno.EIO),
        "an error whose `exceptions` cannot be read, caused by the machine's EROFS": (
            _chained(Unreadable("store"), machine[errno.EROFS]), errno.EROFS),
        "an exception group holding such an error caused by the machine's EDQUOT": (
            ExceptionGroup("teardown", [_chained(SnapshotPublishError("x", 3), machine[errno.EDQUOT])]), errno.EDQUOT),
        "an error with an `exceptions=None` field quoting an I/O error": (SnapshotPublishError(quote), None),
        "the machine's ENOSPC": (machine[errno.ENOSPC], errno.ENOSPC),
        "the machine's EIO, EROFS, EDQUOT, ENFILE": (machine[errno.EROFS], errno.EROFS),
        "an assertion caused by the machine's EIO": (_chained(AssertionError("not saved"), machine[errno.EIO]), errno.EIO),
        "an assertion raised while handling the machine's ENOSPC": (
            _chained(AssertionError("not saved"), context=machine[errno.ENOSPC]), errno.ENOSPC),
        "an exception group holding the machine's EIO": (ExceptionGroup("many", [ValueError("x"), machine[errno.EIO]]), errno.EIO),
        "pytest.fail quoting an I/O error": (AssertionError(quote), None),
        "an assertion subclass quoting an I/O error": (ManifestMismatch(quote), None),
        "an exception named for an error quoting it": (RuntimeError(f"tool said: {quote}"), None),
        "a ValueError of the numbered words": (ValueError(f"[Errno 28] {words[errno.ENOSPC]}"), None),
        "a test's fake OSError with words of its own": (OSError(errno.EIO, "boom, says the test"), None),
        "an OSError of another errno": (FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT)), None),
        "an OSError that has no errno": (OSError("only a message"), None),
    }
    for name, (exc, expected) in cases.items():
        path = tmp_path / f"{len(list(tmp_path.iterdir()))}.jsonl"
        monkeypatch.setenv(mutation.EVIDENCE_ENV, str(path))
        plugin.pytest_sessionstart(None)
        _failure_of(plugin, exc, monkeypatch, path)
        assert mutation.typed_environment_error(path) == expected, name
    # several failures: the first that is the machine's decides; a line cut short by a kill is skipped
    path = tmp_path / "several.jsonl"
    plugin.pytest_sessionstart(None)
    _failure_of(plugin, ManifestMismatch(quote), monkeypatch, path)
    _failure_of(plugin, machine[errno.ENOSPC], monkeypatch, path, "tests/unit/test_x.py::test_b")
    with path.open("a") as out:
        out.write('{"node": "x", "exceptions": [{"type": "builtins.OS')
    assert mutation.typed_environment_error(path) == errno.ENOSPC
    assert mutation.typed_environment_error(tmp_path / "never-written.jsonl") is None


def check_a_clean_pass_that_ran_pytest_does_not_read_its_failure_reports_as_the_machines(tmp_path):
    """With the evidence file in place (pytest ran) the output's failure reports count for nothing, their first
    `E` line included, while a program's diagnostic printed outside them still does; without the file (the child died
    before pytest ran) the output is read as before."""
    import errno

    tmp_path.mkdir()
    quote = f"E   test_x.ArchiveError: OSError: [Errno 5] {os.strerror(errno.EIO)}\n"
    report = f"=== FAILURES ===\n___ test_a ___\n\n    def test_a():\n>       raise\n{quote}\n"
    junit = tmp_path / "junit.xml"
    junit.write_text('<testsuite><testcase classname="tests.unit.test_x" name="test_a"><failure message="x">'
                     "</failure></testcase></testsuite>")
    nothing = lambda path: 100 * GIB
    with pytest.raises(mutation.CleanPassFailed):
        mutation.clean_pass(tmp_path, tmp_path, ["t"], junit, room=nothing,
                            command=_print_and_exit(report, 1, evidence=""))
    with pytest.raises(OSError) as raised:  # no file: nothing typed, and a report is read as it was
        mutation.clean_pass(tmp_path, tmp_path, ["t"], junit, room=nothing, command=_print_and_exit(report, 1))
    assert raised.value.errno == errno.EIO
    printed = f"{report}=== 1 failed in 0.1s ===\ndd: error writing '/dev/full': {os.strerror(errno.ENOSPC)}\n"
    with pytest.raises(OSError) as raised:  # a program's own diagnostic outside the reports: the machine's
        mutation.clean_pass(tmp_path, tmp_path, ["t"], junit, room=nothing,
                            command=_print_and_exit(printed, 1, evidence=""))
    assert raised.value.errno == errno.ENOSPC


# --- C.3 stage 1: a real ENOSPC is read from the exceptions pytest was handed, under every shape and exit status ---

_FULL_DISK = '''\
import errno
import os

import pytest


def _full():
    return OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), "state.json")


class SnapshotPublishError(Exception):
    pass


def _published_over_a_full_disk():
    try:
        raise _full()
    except OSError as exc:
        raise SnapshotPublishError("publish failed") from exc
'''
_ENOSPC_SHAPES = {
    "direct": ("def test_t():\n    raise _full()\n", 1),
    "chained": ("def test_t():\n    _published_over_a_full_disk()\n", 1),
    "grouped": ("def test_t():\n    raise ExceptionGroup('teardown', [ValueError('x'), _full()])\n", 1),
    # the marker names the domain exception, so pytest reports the test as expected to fail and exits 0
    "xfail-chained": ("@pytest.mark.xfail(raises=SnapshotPublishError)\n"
                      "def test_t():\n    _published_over_a_full_disk()\n", 0),
}


def _pytest_run(pytester, monkeypatch, body: str) -> tuple[int, str]:
    """(pytest's exit status, the evidence file its failure-evidence plugin wrote) for a planted test module, run
    in-process as the mutation job runs its tests (the plugin the clean pass and a mutant run load)."""
    evidence = pytester.path / "evidence.jsonl"
    monkeypatch.setenv(mutation.EVIDENCE_ENV, str(evidence))
    pytester.syspathinsert(mutation.PLUGIN_DIR)
    pytester.makepyfile(test_planted=_FULL_DISK + "\n\n" + body)
    result = pytester.runpytest_inprocess("-p", mutation.EVIDENCE_PLUGIN, "-p", "no:cacheprovider", "-p", "no:randomly",
                                          "-p", "no:xdist")
    monkeypatch.delenv(mutation.EVIDENCE_ENV)
    return int(result.ret), evidence.read_text()


@pytest.mark.parametrize("path", ["run_mutant", "clean_pass"])
@pytest.mark.parametrize("shape", sorted(_ENOSPC_SHAPES))
def test_a_real_enospc_is_infrastructure_whatever_its_shape_or_pytests_exit_status(
        shape, path, pytester, monkeypatch, tmp_path):
    """The machine's ENOSPC, raised directly, chained under a domain exception, inside an exception group, and under a
    domain exception an xfail marker names (pytest exits 0), is infrastructure through the mutant run and through the
    clean pass: never a survivor or a kill of the mutant, and never a suite that is not clean."""
    import errno

    body, expected_exit = _ENOSPC_SHAPES[shape]
    code, evidence = _pytest_run(pytester, monkeypatch, body)
    assert code == expected_exit  # the xfail case is the one whose exit status says nothing is wrong
    assert mutation.typed_environment_error(Path(pytester.path) / "evidence.jsonl") == errno.ENOSPC
    command = _print_and_exit("", code, evidence=evidence)
    work = tmp_path / "work"
    work.mkdir()
    if path == "run_mutant":
        run = mutation.run_mutant(work, work, "m.x_f__mutmut_1", ["t"], command=command, room=lambda where: 100 * GIB)
        assert (run.status, run.environment) == ("infrastructure", errno.ENOSPC)
        assert run.status not in ("survived", "killed")
    else:
        with pytest.raises(OSError) as raised:
            mutation.clean_pass(work, work, ["t"], work / "junit.xml", command=command, room=lambda where: 100 * GIB)
        assert raised.value.errno == errno.ENOSPC


def test_the_infrastructure_exit_and_the_assertion_exit_of_a_clean_pass_stay_distinct(pytester, monkeypatch, tmp_path):
    """A clean pass over a real ENOSPC raises an OSError (the shard exits 75); one over a failing assertion that only
    quotes the words raises CleanPassFailed (exit 3), which is no OSError; an xfail-matched assertion is neither."""
    import errno

    quote = f"def test_t():\n    assert False, 'OSError: [Errno 28] {os.strerror(errno.ENOSPC)}'\n"
    code, evidence = _pytest_run(pytester, monkeypatch, quote)
    assert code == 1
    assert mutation.INFRASTRUCTURE_EXIT == 75 and mutation.CLEAN_PASS_FAILED_EXIT == 3
    assert not issubclass(mutation.CleanPassFailed, OSError)
    work = tmp_path / "work"
    work.mkdir()
    junit = work / "junit.xml"
    junit.write_text('<testsuite><testcase classname="t" name="test_t"><failure message="AssertionError: quoted">'
                     "</failure></testcase></testsuite>")
    with pytest.raises(mutation.CleanPassFailed):
        mutation.clean_pass(work, work, ["t"], junit, command=_print_and_exit("", code, evidence=evidence),
                            room=lambda where: 100 * GIB)
    run = mutation.run_mutant(work, work, "m.x_f__mutmut_1", ["t"], command=_print_and_exit("", code, evidence=evidence),
                              room=lambda where: 100 * GIB)
    assert run.status == "killed"
    # the same quote under an xfail marker that matches it: pytest exits 0 and the mutant survives, as before
    marked = ("@pytest.mark.xfail(raises=AssertionError)\n" + quote)
    code, evidence = _pytest_run(pytester, monkeypatch, marked)
    assert code == 0
    run = mutation.run_mutant(work, work, "m.x_f__mutmut_1", ["t"], command=_print_and_exit("", code, evidence=evidence),
                              room=lambda where: 100 * GIB)
    assert run.status == "survived"


# --- C.3 stage 2: an assertion that only quotes the ENOSPC line is a test failure under every --tb format ---

_QUOTED = "OSError: [Errno 28] No space left on device"
_QUOTE_PLACES = {
    "on the first line": f"raise AssertionError({_QUOTED!r})",
    "indented": f"raise AssertionError('    ' + {_QUOTED!r})",
    "across several lines": f"raise AssertionError('transcript:\\nstep 1 ok\\n  ' + {_QUOTED!r} + '\\nstep 3 skipped')",
}
_TRACEBACK_FORMATS = ("line", "short", "no")


def _quoting_run(pytester, monkeypatch, place: str, tb: str) -> tuple[int, str, str]:
    """(pytest's exit status, its printed output, the evidence its plugin wrote) for a planted test whose assertion
    only quotes the ENOSPC line, run in-process under PYTEST_ADDOPTS=--tb=<tb> as a CI job sets it. The run is in
    pytest's CI mode (as on Jenkins, where BUILD_NUMBER is set), whatever host runs this test: its short test summary
    then prints the whole assertion message, so even --tb=no quotes the line there."""
    monkeypatch.setenv("PYTEST_ADDOPTS", f"--tb={tb}")
    monkeypatch.setenv("CI", "true")
    evidence = pytester.path / "evidence.jsonl"
    monkeypatch.setenv(mutation.EVIDENCE_ENV, str(evidence))
    pytester.syspathinsert(mutation.PLUGIN_DIR)
    pytester.makepyfile(test_planted=f"def test_t():\n    {_QUOTE_PLACES[place]}\n")
    result = pytester.runpytest_inprocess("-p", mutation.EVIDENCE_PLUGIN, "-p", "no:cacheprovider", "-p", "no:randomly",
                                          "-p", "no:xdist")
    monkeypatch.delenv(mutation.EVIDENCE_ENV)
    return int(result.ret), result.stdout.str(), evidence.read_text()


@pytest.mark.parametrize("path", ["run_mutant", "clean_pass"])
@pytest.mark.parametrize("tb", _TRACEBACK_FORMATS)
@pytest.mark.parametrize("place", sorted(_QUOTE_PLACES))
def test_an_assertion_that_only_quotes_the_enospc_line_is_a_test_failure_under_every_traceback_format(
        place, tb, path, pytester, monkeypatch, tmp_path):
    """The quoted line is in the printed report (the first line, indented, across several lines): in the failure's
    traceback under --tb=line and --tb=short, and under --tb=no only in the short test summary. Either way the run
    failed by an assertion: a kill of the mutant, a clean pass that is not clean (CleanPassFailed, the shard's
    exit 3), never infrastructure (an OSError, the shard's exit 75)."""
    code, printed, evidence = _quoting_run(pytester, monkeypatch, place, tb)
    assert code == 1
    report, _, summary = printed.partition("short test summary info")
    assert _QUOTED in summary  # pytest's CI-mode summary quotes the whole message, whatever --tb says
    assert (_QUOTED in report) == (tb != "no")  # and the traceback quotes it wherever pytest prints one
    assert mutation.typed_environment_error(Path(pytester.path) / "evidence.jsonl") is None
    command = _print_and_exit(printed, code, evidence=evidence)
    work = tmp_path / "work"
    work.mkdir()
    if path == "run_mutant":
        run = mutation.run_mutant(work, work, "m.x_f__mutmut_1", ["t"], command=command, room=lambda where: 100 * GIB)
        assert (run.status, run.environment) == ("killed", None)
    else:
        junit = work / "junit.xml"
        junit.write_text('<testsuite><testcase classname="t" name="test_t"><failure message="AssertionError">'
                         "</failure></testcase></testsuite>")
        with pytest.raises(mutation.CleanPassFailed) as failed:
            mutation.clean_pass(work, work, ["t"], junit, command=command, room=lambda where: 100 * GIB)
        assert not isinstance(failed.value, OSError)


def test_a_mutants_suspicious_outcome_stays_distinct_from_killed_beside_a_quoted_enospc(pytester, monkeypatch, tmp_path):
    """Two mutants in one shard: one whose test really hit ENOSPC (suspicious, left out of the score, listed as
    infrastructure) and one whose assertion only quotes the line (killed, scored): the quote never turns into the
    machine's failure, and the machine's failure is never a kill."""
    import errno

    real_code, real_printed, real_evidence = _pytest_run_printed(pytester, monkeypatch, "def test_t():\n    raise _full()\n")
    quote_code, quote_printed, quote_evidence = _quoting_run(pytester, monkeypatch, "on the first line", "short")
    assert (real_code, quote_code) == (1, 1)
    runs = {1: (real_printed, real_code, real_evidence), 2: (quote_printed, quote_code, quote_evidence)}
    script = ("import os, sys\nn = int(os.environ['MUTANT_UNDER_TEST'].rpartition('_')[2])\n"
              f"text, code, evidence = {runs!r}[n]\n"
              "open(os.environ['RALPHD_FAILURE_EVIDENCE'], 'w').write(evidence)\nsys.stdout.write(text); sys.exit(code)\n")
    out = _area(tmp_path, 2)

    def runner(*args, command, **kwargs):
        return mutation.run_mutant(*args, command=lambda tests: [sys.executable, "-c", script],
                                   room=lambda where: 100 * GIB, **kwargs)

    result = _quiet_shard(tmp_path, out, 2, runner=runner)
    outcomes = {m["id"].rpartition("_")[2]: m["outcome"] for m in result["mutants"]}
    assert outcomes == {"1": "suspicious", "2": "killed"}
    assert outcomes["1"] != outcomes["2"]
    assert result["infrastructure"] == ["ralphd.engine.pricing.x_cost__mutmut_1"]
    merged = mutation.merge_results([result])
    assert (merged["killed"], merged["suspicious"]) == (1, 1)


def _pytest_run_printed(pytester, monkeypatch, body: str) -> tuple[int, str, str]:
    """`_pytest_run`, with the report pytest printed as well."""
    evidence = pytester.path / "evidence.jsonl"
    monkeypatch.setenv(mutation.EVIDENCE_ENV, str(evidence))
    pytester.syspathinsert(mutation.PLUGIN_DIR)
    pytester.makepyfile(test_planted=_FULL_DISK + "\n\n" + body)
    result = pytester.runpytest_inprocess("-p", mutation.EVIDENCE_PLUGIN, "-p", "no:cacheprovider", "-p", "no:randomly",
                                          "-p", "no:xdist")
    monkeypatch.delenv(mutation.EVIDENCE_ENV)
    return int(result.ret), result.stdout.str(), evidence.read_text()


def test_the_text_reading_of_a_tb_line_report_takes_the_exception_line_and_not_a_messages_later_lines():
    """With no evidence file the report's text is all there is. `--tb=line` prints no per-test header: the message's
    later lines are the test's, and only the first `E` line names what was raised."""
    quoted = ("=== FAILURES ===\nE   AssertionError: transcript:\nstep 1 ok\n  " + _QUOTED + "\n"
              "/w/test_x.py:2: AssertionError: transcript:\n=== short test summary info ===\n"
              "FAILED test_x.py::test_t - AssertionError: transcript:\n1 failed in 0.1s\n")
    raised = ("=== FAILURES ===\nE   " + _QUOTED + ": 'state.json'\n/w/test_x.py:3: " + _QUOTED + ": 'state.json'\n"
              "=== short test summary info ===\nFAILED test_x.py::test_t - " + _QUOTED + "\n1 failed in 0.1s\n")
    assert mutation.environment_error(quoted) is None
    assert mutation.environment_error(raised) == 28
    # what a program printed after the reports still counts
    assert mutation.environment_error(quoted + "dd: error writing 'x': No space left on device\n") == 28
