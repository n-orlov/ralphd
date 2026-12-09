"""The in-shard mutation runtime (docs/testing.md "Mutation testing"): `max_children` computed from
the shard's memory, the per-test bound computed from the clean pass, a mutant that fails only by the
bound scored as a timeout, and the memory-stall watchdog over `/proc/pressure/memory`. Memory,
pressure and durations are fake files and values, the watchdog's clock is injected, and nothing
sleeps.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
from pathlib import Path

import pytest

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


def _print_and_exit(text: str, code: int):
    return lambda tests: [sys.executable, "-c",
                          f"import sys; sys.stdout.write({text!r}); sys.exit({code})"]


THREAD_TIMEOUT = ("+++++ Timeout +++++\nTimeout (>10.0s) from pytest-timeout.\n"
                  "~~~~ Stack of MainThread ~~~~\n")
SIGNAL_TIMEOUT = ("FAILED tests/unit/test_x.py::test_f - Failed: Timeout >10.0s\n"
                  "1 failed in 10.02s\n")
ASSERTION = "FAILED tests/unit/test_x.py::test_f - AssertionError: assert 1 == 2\n1 failed\n"
BOTH = SIGNAL_TIMEOUT + ASSERTION


@pytest.mark.parametrize(("output", "status"), [
    (THREAD_TIMEOUT, "timeout"),
    (SIGNAL_TIMEOUT, "timeout"),
    (ASSERTION, "killed"),
    (BOTH, "killed"),  # a test failed by an assertion too: the mutant was caught
])
def test_a_mutant_whose_only_failing_test_failed_by_the_bound_is_a_timeout_not_a_kill(
        tmp_path, output, status):
    result = mutation.run_mutant(tmp_path, tmp_path, "m.x_f__mutmut_1", ["tests/unit/test_x.py"],
                                 command=_print_and_exit(output, 1))
    assert result.status == status


def test_a_run_that_is_stopped_is_aborted_not_scored(tmp_path):
    stop = threading.Event()
    stop.set()
    forever = lambda tests: [sys.executable, "-c", "import threading; threading.Event().wait()"]  # noqa: E731
    result = mutation.run_mutant(tmp_path, tmp_path, "m.x_f__mutmut_1", ["t"], command=forever,
                                 stop=stop, poll=0.01)
    assert result.status == "aborted"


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


def _area(tmp_path: Path) -> Path:
    out = tmp_path / "area"
    (out / "mutants").mkdir(parents=True)
    mutants = [{"id": f"ralphd.engine.pricing.x_cost__mutmut_{i}", "file": "src/ralphd/engine/pricing.py",
                "function": "x_cost", "line": i, "string_literal": i == 4} for i in range(1, 6)]
    (out / "manifest.json").write_text(json.dumps({"area": "spend", "mutants": mutants}))
    (out / "mutants" / "mutmut-stats.json").write_text(json.dumps({
        "tests_by_mangled_function_name": {"ralphd.engine.pricing.x_cost": ["tests/unit/test_p.py::test_a"]},
        "duration_by_test": {}, "stats_time": 0}))
    return out


TIMING = mutation.AreaTiming(1.0, 1.0, 2.0, "plan", "plan", "plan")


def test_a_shard_records_its_children_bound_and_each_outcome(tmp_path):
    out = _area(tmp_path)
    seen: dict[str, object] = {}
    statuses = {1: "killed", 2: "survived", 3: "timeout", 5: "no tests"}

    def clean(root, tree, tests, junit):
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


def test_a_stalled_shard_exits_with_the_infrastructure_status_and_writes_no_result(
        tmp_path, monkeypatch, capsys):
    out = _area(tmp_path)
    pressure = tmp_path / "memory"
    Pressure(pressure, [50.0])
    monkeypatch.setattr(mutation, "PRESSURE_FILE", str(pressure))
    monkeypatch.setattr(mutation, "STALL_INTERVAL", 0.0)
    monkeypatch.setattr(mutation, "shard_memory", lambda: (8 * GIB, "MemAvailable"))
    monkeypatch.setattr(mutation, "clean_pass", lambda root, tree, tests, junit: (1.0, {}))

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
