"""The docker tier's shared test image: the first live user builds it, the
last one removes it, and concurrent users never build or remove it under
each other (`tests/docker_image_share.py`)."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path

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



# --- the prebuilt job base (RALPHD_TEST_JOB_BASE) ---------------------------------------------

BASE_REF = "registry.invalid/l2/job-base:0123abcd"


def _stub_docker(tmp_path, *, have: set[str], pull_ok: bool = True):
    """A docker CLI that records its argv (and the recipe a build was given) and answers
    `image inspect` for the refs in `have`."""
    log = tmp_path / "argv.log"
    stub = tmp_path / "docker"
    cases = "".join(f'  "image inspect {ref}") exit 0;;\n' for ref in sorted(have))
    stub.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{log}"\n'
        f'case "$1 $2 $3" in\n{cases}  "image inspect "*) exit 1;;\nesac\n'
        f'case "$1" in pull) exit {0 if pull_ok else 1};;\n'
        f'  build) cp "$4" "{tmp_path}/recipe";;\nesac\n'
        "exit 0\n")
    stub.chmod(0o755)
    return str(stub), log


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    (r / "container").mkdir(parents=True)
    (r / "container" / "Dockerfile").write_text(
        "FROM python:3.12-slim\nRUN apt-get update \\\n    && true\n"
        "COPY . /opt/ralphd\nRUN pip install /opt/ralphd\nENTRYPOINT [\"x\"]\n")
    return r


def test_without_the_variable_nothing_runs_and_the_caller_builds(tmp_path, monkeypatch, repo):
    monkeypatch.delenv(share.JOB_BASE_ENV, raising=False)
    docker, log = _stub_docker(tmp_path, have=set())
    assert share.job_image_from_base(docker, "ralphd:test-x-base", run_tag="ralphd:test-x-job",
                                     repo=repo) is False
    assert not log.exists()


def test_the_base_is_pulled_and_only_the_recipes_tail_is_built_on_it(tmp_path, monkeypatch,
                                                                      repo):
    monkeypatch.setenv(share.JOB_BASE_ENV, BASE_REF)
    monkeypatch.delenv(share.PIP_INDEX_ENV, raising=False)
    monkeypatch.setattr(share.tempfile, "gettempdir", lambda: str(tmp_path))
    docker, log = _stub_docker(tmp_path, have=set())
    assert share.job_image_from_base(docker, "ralphd:test-x-base", run_tag="ralphd:test-x-job",
                                     repo=repo, labels=["--label", "ralphd.run=x"]) is True
    calls = log.read_text().splitlines()
    assert calls[:3] == ["image inspect ralphd:test-x-job", f"image inspect {BASE_REF}",
                         f"pull -q {BASE_REF}"]
    assert calls[3].startswith("build -q -f ") and calls[3].endswith(
        f"-t ralphd:test-x-job --label ralphd.run=x {repo}")
    assert calls[4:] == ["tag ralphd:test-x-job ralphd:test-x-base"]
    assert (tmp_path / "recipe").read_text() == (
        f"FROM {BASE_REF}\nCOPY . /opt/ralphd\nRUN pip install /opt/ralphd\n"
        "ENTRYPOINT [\"x\"]\n")


def test_the_next_module_of_the_run_only_tags_the_runs_image(tmp_path, monkeypatch, repo):
    monkeypatch.setenv(share.JOB_BASE_ENV, BASE_REF)
    monkeypatch.setattr(share.tempfile, "gettempdir", lambda: str(tmp_path))
    docker, log = _stub_docker(tmp_path, have={"ralphd:test-x-job"})
    assert share.job_image_from_base(docker, "ralphd:test-x-base", run_tag="ralphd:test-x-job",
                                     repo=repo) is True
    assert log.read_text().splitlines() == ["image inspect ralphd:test-x-job",
                                            "tag ralphd:test-x-job ralphd:test-x-base"]


def test_a_base_that_cannot_be_pulled_fails_instead_of_building(tmp_path, monkeypatch, repo):
    monkeypatch.setenv(share.JOB_BASE_ENV, BASE_REF)
    monkeypatch.setattr(share.tempfile, "gettempdir", lambda: str(tmp_path))
    docker, log = _stub_docker(tmp_path, have=set(), pull_ok=False)
    with pytest.raises(AssertionError, match="could not be pulled"):
        share.job_image_from_base(docker, "ralphd:test-x-base", run_tag="ralphd:test-x-job",
                                  repo=repo)
    assert "build" not in log.read_text()



# --- the pip index CI chose reaches the job tail's build (RALPHD_TEST_PIP_INDEX_URL) ---------------------------
CACHE_PIP = "http://cache.example.invalid/pypi/simple"


@pytest.fixture
def real_repo(tmp_path):
    """A checkout whose container/Dockerfile is the real one: its tail installs ralphd in the pip-packages stage,
    which declares the pip index ARG (public default)."""
    r = tmp_path / "real-repo"
    (r / "container").mkdir(parents=True)
    (r / "container" / "Dockerfile").write_text(
        (Path(__file__).resolve().parents[3] / "container" / "Dockerfile").read_text())
    return r


@pytest.mark.parametrize("chosen", [CACHE_PIP, "", None], ids=["cache", "fallback", "unset"])
def test_the_job_tail_build_takes_the_chosen_pip_index_and_its_public_default_on_fallback(
        tmp_path, monkeypatch, real_repo, chosen):
    monkeypatch.setenv(share.JOB_BASE_ENV, BASE_REF)
    monkeypatch.setattr(share.tempfile, "gettempdir", lambda: str(tmp_path))
    if chosen is None:
        monkeypatch.delenv(share.PIP_INDEX_ENV, raising=False)
    else:
        monkeypatch.setenv(share.PIP_INDEX_ENV, chosen)
    docker, log = _stub_docker(tmp_path, have={BASE_REF})
    assert share.job_image_from_base(docker, "ralphd:test-x-base", run_tag="ralphd:test-x-job",
                                     repo=real_repo) is True
    [build] = [c for c in log.read_text().splitlines() if c.startswith("build ")]
    words = build.split()
    assert words[:3] == ["build", "-q", "-f"] and words[-3:] == ["-t", "ralphd:test-x-job", str(real_repo)]
    given = [words[i + 1] for i, w in enumerate(words) if w == "--build-arg"]
    assert given == ([f"PIP_INDEX_URL={CACHE_PIP}"] if chosen else []), build
    recipe = (tmp_path / "recipe").read_text()
    assert recipe.startswith(f"FROM {BASE_REF} AS runtime\nFROM runtime AS pip-packages\n")
    assert "ARG PIP_INDEX_URL=https://pypi.org/simple\n" in recipe  # what the fallback leaves in effect
    assert '--index-url "${PIP_INDEX_URL}"' in recipe


def test_a_job_tail_that_declares_no_pip_index_gets_no_argument(tmp_path, monkeypatch, repo):
    monkeypatch.setenv(share.JOB_BASE_ENV, BASE_REF)
    monkeypatch.setenv(share.PIP_INDEX_ENV, CACHE_PIP)
    monkeypatch.setattr(share.tempfile, "gettempdir", lambda: str(tmp_path))
    docker, log = _stub_docker(tmp_path, have={BASE_REF})
    assert share.job_image_from_base(docker, "ralphd:test-x-base", run_tag="ralphd:test-x-job", repo=repo)
    assert "--build-arg" not in log.read_text()


# --- which docker-tier fixtures take the prebuilt base, and that they still build without it -------
# The two modules below need a genuine job container, not proof of how it was built, so on CI they
# take the job image Prepare published (job-base plus the recipe's thin tail) and build the whole
# `container/Dockerfile` only when `job_image_from_base` declines (no RALPHD_TEST_JOB_BASE: local dev,
# a site without CI images). `test_image_real_build` exists to prove a real build, so it never does.
_REPO_ROOT = Path(__file__).resolve().parents[3]
_TAKES_THE_BASE = {
    "tests/e2e/test_docker_sibling_e2e.py": "test_image",   # test_control_plane_auth_docker's image
    "tests/e2e/test_engine_uid_boundary_docker.py": "pytest_image",
}


def _fixture_source(module: str, name: str) -> str:
    import ast
    text = (_REPO_ROOT / module).read_text()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(text, node) or ""
    return ""


def fallback_problems(module: str, source: str) -> list[str]:
    """The fixture builds `container/Dockerfile` in full only inside the branch where
    `job_image_from_base` returned False."""
    gate = "if not docker_image_share.job_image_from_base("
    full = 'str(REPO / "container" / "Dockerfile")'
    if gate not in source:
        return [f"{module}: the fixture does not try the prebuilt job base first"]
    if full not in source:
        return [f"{module}: the fixture has no full container/Dockerfile build to fall back to"]
    before, after = source.split(gate, 1)
    if full in before:
        return [f"{module}: the fixture builds container/Dockerfile before trying the prebuilt base"]
    head_indent = len(before.rsplit("\n", 1)[-1])
    body = []
    for line in after.split("\n")[1:]:   # the branch: every line indented past the `if`
        if line.strip() and len(line) - len(line.lstrip()) <= head_indent:
            break
        body.append(line)
    if full not in "\n".join(body):
        return [f"{module}: the full container/Dockerfile build is not the fallback branch"]
    return []


@pytest.mark.parametrize("module", sorted(_TAKES_THE_BASE))
def test_a_job_container_fixture_takes_the_base_and_builds_in_full_without_it(module):
    assert fallback_problems(module, _fixture_source(module, _TAKES_THE_BASE[module])) == []


def test_control_plane_auth_takes_its_image_from_the_sibling_fixture():
    text = (_REPO_ROOT / "tests/e2e/test_control_plane_auth_docker.py").read_text()
    assert "from tests.e2e.test_docker_sibling_e2e import" in text and "    test_image," in text
    assert "container/Dockerfile\"" not in text and '"container" / "Dockerfile"' not in text


def test_the_real_build_module_never_takes_the_prebuilt_base():
    text = (_REPO_ROOT / "tests/e2e/test_image_real_build.py").read_text()
    assert "job_image_from_base" not in text and share.JOB_BASE_ENV not in text


@pytest.mark.parametrize("name,old,new", [
    ("no-base-attempt", "if not docker_image_share.job_image_from_base(", "if not False and ("),
    ("full-build-first", "if not docker_image_share.job_image_from_base(",
     ('subprocess.run([REAL_DOCKER, "build", "-f", str(REPO / "container" / "Dockerfile")])\n'
      "    if not docker_image_share.job_image_from_base(")),
])
def test_a_fixture_that_skips_the_base_or_builds_first_fails_the_guard(name, old, new):
    module = "tests/e2e/test_engine_uid_boundary_docker.py"
    source = _fixture_source(module, "pytest_image")
    assert old in source
    assert fallback_problems(module, source.replace(old, new, 1)), name
