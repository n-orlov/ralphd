"""The docker tier's shared test image: the first live user builds it, the
last one removes it, and concurrent users never build or remove it under
each other (`tests/docker_image_share.py`)."""

from __future__ import annotations

import json
import subprocess
import sys
import threading

import pytest

from tests import docker_image_share as share


@pytest.fixture
def live_pids():
    """Pids of real, live processes, which end when the test does."""
    procs: list[subprocess.Popen] = []

    def spawn(n: int) -> list[int]:
        for _ in range(n):
            procs.append(subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stdin.read()"],
                stdin=subprocess.PIPE))
        return [p.pid for p in procs[-n:]]

    yield spawn
    for p in procs:
        p.stdin.close()
        p.wait(timeout=30)


def _dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait(timeout=30)
    return p.pid


class Recorder:
    def __init__(self):
        self.builds = 0
        self.removes = 0

    def build(self):
        self.builds += 1

    def remove(self):
        self.removes += 1


def test_the_first_user_builds_and_the_last_user_removes(tmp_path, live_pids):
    state = share.state_path("ralphd:test-x", tmp_path)
    a, b = live_pids(2)
    rec = Recorder()
    share.acquire(state, rec.build, pid=a)
    share.acquire(state, rec.build, pid=b)
    assert rec.builds == 1
    assert sorted(share.users(state)) == sorted([a, b])
    share.release(state, rec.remove, pid=a)
    assert rec.removes == 0, "a live user is still on the image"
    share.release(state, rec.remove, pid=b)
    assert rec.removes == 1
    assert share.users(state) == []


def test_a_serial_run_builds_and_removes_once_per_module(tmp_path, live_pids):
    state = share.state_path("ralphd:test-x", tmp_path)
    (pid,) = live_pids(1)
    rec = Recorder()
    for _ in range(2):
        share.acquire(state, rec.build, pid=pid)
        share.release(state, rec.remove, pid=pid)
    assert (rec.builds, rec.removes) == (2, 2)


def test_a_dead_user_neither_pins_the_image_nor_skips_a_build(tmp_path, live_pids):
    state = share.state_path("ralphd:test-x", tmp_path)
    state.write_text(json.dumps([_dead_pid()]))
    (pid,) = live_pids(1)
    rec = Recorder()
    share.acquire(state, rec.build, pid=pid)
    assert rec.builds == 1
    share.release(state, rec.remove, pid=pid)
    assert rec.removes == 1


def test_a_missing_image_is_rebuilt_even_with_a_live_user(tmp_path, live_pids):
    state = share.state_path("ralphd:test-x", tmp_path)
    a, b = live_pids(2)
    rec = Recorder()
    share.acquire(state, rec.build, pid=a)
    share.acquire(state, rec.build, present=lambda: False, pid=b)
    assert rec.builds == 2


def test_a_failed_build_registers_no_user(tmp_path, live_pids):
    state = share.state_path("ralphd:test-x", tmp_path)
    (pid,) = live_pids(1)

    def broken():
        raise AssertionError("build failed")

    with pytest.raises(AssertionError):
        share.acquire(state, broken, pid=pid)
    assert share.users(state) == []


def test_concurrent_users_build_once(tmp_path, live_pids):
    state = share.state_path("ralphd:test-x", tmp_path)
    pids = live_pids(6)
    rec = Recorder()
    inside = []
    overlap = []
    start = threading.Barrier(len(pids))

    def build():
        inside.append(1)
        overlap.append(len(inside))
        rec.build()
        inside.pop()

    def user(pid):
        start.wait(timeout=30)
        share.acquire(state, build, pid=pid)

    threads = [threading.Thread(target=user, args=(p,)) for p in pids]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert rec.builds == 1
    assert max(overlap) == 1
    assert sorted(share.users(state)) == sorted(pids)
