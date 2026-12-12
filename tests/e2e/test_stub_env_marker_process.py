"""Task 040: the stub's `.stub-env.json` environment marker is written atomically.

The defect this pins was pre-existing and cost a fast lane its green: `<run>/.stub-env.json` existed
but held zero bytes, because `tests/stub-pi/pi` dumped it with a plain `open(path, "w")` (which
truncates before the first byte is written) while a test polled for mere existence.

These nodes run the real stub as a process: one invocation leaves one parsable marker and no temp
file, a reader polling while invocations keep re-dumping a padded environment never sees a partial
document, and a real hold leaves the phase name in its entered marker. The source-level half of the
fix and the readers' waiting live in tests/component/docs/test_stub_env_marker_atomic.py.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from tests.event_wait import scaled

# the gate runs these nodes, as it ran them below e2e
pytestmark = pytest.mark.gate

REPO = Path(__file__).resolve().parent.parent.parent
STUB_PI = REPO / "tests" / "stub-pi" / "pi"
MARKER = ".stub-env.json"


def _run_stub(run_dir: Path, extra_env: dict | None = None) -> None:
    env = {
        "PATH": f"{STUB_PI.parent}:{Path(sys.executable).parent}:{os.environ['PATH']}",
        "HOME": os.environ.get("HOME", "/tmp"),
        "STUB_RUN_DIR": str(run_dir),
        **(extra_env or {}),
    }
    res = subprocess.run([str(STUB_PI)], input="unrecognized phase prompt\n",
                         env=env, capture_output=True, text=True, timeout=scaled(60))
    assert res.returncode == 0, res.stderr



def test_a_real_invocation_leaves_one_parsable_marker_and_no_temp(tmp_path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    _run_stub(run_dir, {"PROBE_MARKER_KEY": "probe-value"})

    marker = run_dir / MARKER
    assert json.loads(marker.read_text())["PROBE_MARKER_KEY"] == "probe-value"
    leftovers = [p.name for p in run_dir.iterdir()
                 if p.name.startswith(MARKER) and p.name != MARKER]
    assert leftovers == [], f"temp env dumps left behind: {leftovers}"


def test_a_concurrent_reader_never_sees_a_partial_env_marker(tmp_path) -> None:
    """The failure mode itself: a reader polling the marker while invocations
    keep re-dumping it. The dumped environment is padded so that a
    non-atomic write would take many write() calls (json.dump streams), which
    is what made the zero-byte/partial read observable on a loaded host in
    the first place.
    """
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    # One env var is capped at 128KiB (MAX_ARG_STRLEN), so pad across several.
    pad_len = 100_000
    pad_env = {f"PROBE_PAD_{i}": "p" * pad_len for i in range(4)}
    marker = run_dir / MARKER

    errors: list[str] = []
    reads = {"parsed": 0}

    def dump_repeatedly() -> None:
        for i in range(6):
            _run_stub(run_dir, {**pad_env, "PROBE_ROUND": str(i)})

    writer = threading.Thread(target=dump_repeatedly)
    writer.start()
    try:
        while writer.is_alive():
            try:
                doc = json.loads(marker.read_text())
            except FileNotFoundError:
                continue
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                errors.append(f"partial read: {exc}")
                continue
            reads["parsed"] += 1
            assert all(len(doc.get(k, "")) == pad_len for k in pad_env), \
                "a reader saw a document whose values were not fully written"
    finally:
        writer.join(timeout=120)

    assert errors == [], errors[:3]
    assert reads["parsed"] > 0, "the reader never observed the marker at all"
    assert json.loads(marker.read_text())["PROBE_ROUND"] == "5"


# --- the hold-entered markers ----------------------------------------------
#
# Same defect class, different marker: the fast lane at ca76ee9b0 failed
# tests/test_e2e.py::test_open_events_reader_does_not_hold_an_exhausted_engine_up
# with `assert '' == 'worker'` -- `wait_hold_entered` saw
# `<hold>.stub-hold-entered` exist and read it before the stub's plain
# `open(path, "w")` had written the phase name.


def test_a_real_hold_leaves_the_phase_name_in_the_marker_and_no_temp(
        tmp_path) -> None:
    hold = tmp_path / "hold"
    hold.write_text("")  # released already: the stub returns at once
    _run_stub(tmp_path, {"STUB_HOLD_FILE": str(hold),
                         "STUB_HOLD_TIMEOUT_S": "5"})
    marker = tmp_path / "hold.stub-hold-entered"
    assert marker.read_text() == "*"  # no STUB_HOLD_PHASE: every phase
    assert not list(tmp_path.glob("hold.stub-hold-entered.tmp.*"))
