"""Conformance: the SPEC sections that describe the stack, the module map, the test suite and the
decision records say what the repository holds, and each is owned by one test here.

Each clause reads one SPEC section through the session corpus and checks what the section states
against the tree: the names it cites are names the code (or the container recipe, the project file,
the test tree) has, the paths it lists exist, and the things it calls retired are gone. A clause
whose section drifts fails with its id. The clauses are the owners (`covers`) of SPEC sections 1, 2,
3.5, 14 (with 14.1 to 14.4), 15, 16 and 17.
"""

from __future__ import annotations

import functools
import re
import tomllib
import pytest

from tests.covers import covers
from tests.doc_corpus import (
    REPO_ROOT, Clause, Corpus, assert_clause, drift_failures, repeated_work, within,
)

SPEC = "SPEC.md"
# assembled from two halves, so this module sets no STUB_* variable itself
LIVE_ENGINE_KNOB = "STUB" + "_DOCKER_LIVE_ENGINE"
CODE_ROOT = REPO_ROOT / "src" / "ralphd"


# --------------------------------------------------------------------------
# what the tree holds, read once per session
# --------------------------------------------------------------------------

@functools.cache
def _code() -> str:
    """Every source file of the package (modules, prompts, the hub bundle), as one text."""
    return "\n".join(p.read_text(encoding="utf-8", errors="replace")
                     for p in sorted(CODE_ROOT.rglob("*"))
                     if p.suffix in {".py", ".md", ".js", ".html", ".css", ".json", ".yaml"}
                     and "__pycache__" not in p.parts)


@functools.cache
def _file(rel: str) -> str:
    return (REPO_ROOT / rel).read_text(encoding="utf-8", errors="replace")


@functools.cache
def _pyproject() -> dict:
    return tomllib.loads(_file("pyproject.toml"))


@functools.cache
def _test_modules() -> dict[str, tuple[str, ...]]:
    """basename -> every repo-relative path a test module of that name has."""
    found: dict[str, list[str]] = {}
    for path in sorted((REPO_ROOT / "tests").rglob("test_*.py")):
        found.setdefault(path.name, []).append(path.relative_to(REPO_ROOT).as_posix())
    return {name: tuple(paths) for name, paths in found.items()}


@functools.cache
def _tests_text() -> str:
    return "\n".join(p.read_text(encoding="utf-8", errors="replace")
                     for p in sorted((REPO_ROOT / "tests").rglob("*.py")))


@functools.cache
def _dockerfile_args() -> dict[str, str]:
    return dict(re.findall(r"^ARG (\w+)=(\S+)$", _file("container/Dockerfile"), re.M))


# --------------------------------------------------------------------------
# what a section says: each parse runs once per section, through the corpus
# --------------------------------------------------------------------------

def _backticked(section: str) -> frozenset[str]:
    return frozenset(re.findall(r"`([^`\n]+)`", section))


def _module_rows(section: str) -> tuple[str, ...]:
    """The paths of the module map's rows (`{a,b}` expanded)."""
    rows = []
    for path in re.findall(r"^\| `(src/ralphd/[^`]+)` \|", section, re.M):
        brace = re.search(r"\{([^}]*)\}", path)
        if brace:
            rows += [path.replace(brace.group(0), alt) for alt in brace.group(1).split(",")]
        else:
            rows.append(path)
    return tuple(rows)


def _requirement_ids(section: str) -> tuple[str, ...]:
    return tuple(re.findall(r"^\| \*\*(R\d+)\*\*", section, re.M))


def _numbered_entries(section: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"^(\d+)\. \*\*", section, re.M))


def _count_claims(section: str) -> tuple[str, ...]:
    """A module or test count the section states (a count belongs to the collection)."""
    return tuple(m.group(0) for m in re.finditer(
        r"(?:\*\*)?~?\d+ (?:`test_\*\.py` modules|test functions|tests|modules)\b", section))


def _guarded_refs(section: str) -> tuple[tuple[str, str | None], ...]:
    """(test file, test name or name prefix) for each path and `::name` the invariant table
    cites in its last column; a `::name` belongs to the last path of its row."""
    refs: list[tuple[str, str | None]] = []
    for line in section.splitlines():
        if not line.startswith("| "):
            continue
        current = None
        for token in re.findall(r"`([^`\n]+)`", line.rsplit("|", 2)[-2]):
            whole = re.match(r"(tests/[\w/.-]+\.py)(?:::(\S+))?$", token)
            if whole:
                current, name = whole.group(1), whole.group(2)
            elif token.startswith("::") and current:
                name = token[2:]
            else:
                continue
            refs.append((current, name.rstrip("*") if name else None))
    return tuple(refs)


def _modules_named(section: str) -> frozenset[str]:
    return frozenset(re.findall(r"`(test_\w+\.py)`", section))


_RUNTIMES_BUILT = re.compile(r"[Aa]gent runtimes beyond the (.*?)\s+harnesses", re.S)
# a runtime called not built, however the section words it: the parenthesis after "agent
# runtimes ...", or a "no X / Y backend"
_RUNTIMES_NOT_BUILT = (re.compile(r"[Aa]gent runtimes[^(.·]{0,80}\(([^)]*)\)", re.S),
                       re.compile(r"\bno ([^·.;()]*?) backends?\b", re.S))
_NOT_A_RUNTIME = frozenset({"no", "backend", "backends", "for", "one", "and", "or", "the", "a"})


def _runtime_claims(section: str) -> tuple[tuple[frozenset[str], ...], frozenset[str], bool]:
    """What the section says about agent runtimes: the harness lists it calls built ("agent
    runtimes beyond the `a`, `b` harnesses"), every runtime it calls not built ("Claude Code"
    spelled as the harness name `claude-code`), and whether it says there is no adapter
    interface."""
    built = tuple(frozenset(re.findall(r"`([^`]+)`", m.group(1)))
                  for m in _RUNTIMES_BUILT.finditer(section))
    not_built: set[str] = set()
    for pattern in _RUNTIMES_NOT_BUILT:
        for named in pattern.findall(section):
            named = re.sub(r"claude[\s-]+code", "claude-code", named.lower())
            not_built |= set(re.findall(r"[a-z][\w-]*", named)) - _NOT_A_RUNTIME
    no_interface = bool(re.search(r"\bno adapter\s+interface", section))
    return built, frozenset(not_built), no_interface


def _selected_markers(section: str) -> frozenset[str]:
    found = set()
    for expr in re.findall(r"-m\s+(?:'([^']*)'|(\w+))", section):
        found |= {w for w in re.findall(r"[a-z_]+", expr[0] or expr[1]) if w not in {"not", "and", "or"}}
    return frozenset(found)


# --------------------------------------------------------------------------
# the checks
# --------------------------------------------------------------------------

def _cites(corpus: Corpus, heading: str, names: tuple[str, ...], where) -> list[str]:
    """Each name the section must cite, as a token of its own, and that `where()` (a text of the
    tree) holds."""
    cited = corpus.parsed_section(SPEC, heading, _backticked)
    label = heading.strip("# ").split(" ")[0]
    problems = []
    for name in names:
        pattern = re.compile(rf"(?<![\w-]){re.escape(name)}(?![\w-])")
        if not any(pattern.search(token) for token in cited):
            problems.append(f"SPEC {label} no longer cites `{name}`")
        elif name not in where():
            problems.append(f"SPEC {label} cites `{name}`, which the tree does not have")
    return problems


@functools.cache
def _runner_classes() -> dict[str, type]:
    """harness -> the class of the runner an iteration on it is given (`build_runner`, the
    function `ralphctl llm test` uses), each checked to be an `AgentRunner`."""
    from ralphd.engine.llm_ping import build_runner
    from ralphd.engine.runner import AgentRunner
    runners = {name: build_runner(name, REPO_ROOT) for name in _harnesses()}
    return {name: type(runner) for name, runner in runners.items()
            if isinstance(runner, AgentRunner)}


def _harnesses() -> tuple[str, ...]:
    from ralphd.engine.config import HARNESSES
    return HARNESSES


def _runtimes(corpus: Corpus, heading: str) -> list[str]:
    """The section's statement of which agent runtimes exist matches the harnesses the engine
    dispatches on: every list it calls built is `config.HARNESSES`, no runtime it calls not built
    has a harness, and it does not deny the `AgentRunner` interface the runners share."""
    label = heading.strip("# ").split(" ")[0]
    built, not_built, no_interface = corpus.parsed_section(SPEC, heading, _runtime_claims)
    problems = [] if built else [f"SPEC {label} no longer states which agent runtimes are built"]
    problems += [f"SPEC {label} calls {sorted(names)} the built harnesses, but config.HARNESSES "
                 f"is {list(_harnesses())}" for names in built if names != set(_harnesses())]
    problems += [f"SPEC {label} calls the runtime {name} not built, but the engine has a harness "
                 "for it" for name in sorted(not_built)
                 if name in _harnesses() or (CODE_ROOT / "harness" / f"{name}.py").is_file()]
    if no_interface and "class AgentRunner(Protocol)" in _file("src/ralphd/engine/runner.py"):
        problems.append(f"SPEC {label} says there is no adapter interface, but every runner is "
                        "an AgentRunner")
    return problems


def _why(corpus: Corpus) -> list[str]:
    problems = _cites(corpus, "## 1. ", (
        "classify_fault", "INFRA_RETRY_PHASES", "operator-termination.json",
        "RALPHD_SELF_CONTAINER_ID", "steering_pending_at_verified", "costPriced",
        "costDerivedUSD", "unconsumedSteering", "schemaVersion", "llm-wiring.json",
        "env-wiring.json", "host.json", "ralphd.role", "ralphd.run"), _code)
    ids_ = corpus.parsed_section(SPEC, "## 1. ", _requirement_ids)
    if ids_ != tuple(f"R{n}" for n in range(1, 13)):
        problems.append(f"SPEC 1's acceptance bar lists {ids_}, not R1 to R12 in order")
    scripts = _pyproject()["project"]["scripts"]
    cited = corpus.parsed_section(SPEC, "## 1. ", _backticked)
    problems += [f"SPEC 1 names the executable `{name}`, which pyproject declares no script for"
                 for name in ("ralphctl", "ralphd-engine") if name in cited and name not in scripts]
    problems += _runtimes(corpus, "## 1. ")
    return problems


def _stack(corpus: Corpus) -> list[str]:
    project = _pyproject()["project"]
    cited = corpus.parsed_section(SPEC, "## 2. ", _backticked)
    problems = [f"SPEC 2 no longer cites `{token}`" for token in (
        "ralphd.cli.main:main", "ralphd.engine.main:main", "hatchling",
        'DOCKER = os.environ.get("RALPHD_DOCKER", "docker")', "STREAM_LIMIT = 16 MiB",
        "line-length = 100", 'target-version = "py311"', "asyncio_mode = \"auto\"")
        if not any(token in c for c in cited)]
    if project["requires-python"] != ">=3.11":
        problems.append(f"pyproject requires {project['requires-python']}, SPEC 2 says Python >= 3.11")
    if project["scripts"] != {"ralphctl": "ralphd.cli.main:main",
                              "ralphd-engine": "ralphd.engine.main:main"}:
        problems.append("pyproject's console scripts are not the two SPEC 2 names")
    problems += [f"SPEC 2 does not name the runtime dependency `{dep}`"
                 for dep in project["dependencies"] if dep not in cited]
    problems += [f"SPEC 2 does not name the agent harness `{name}`"
                 for name in _harnesses() if name not in cited]
    if len(project["dependencies"]) != 3:
        problems.append("SPEC 2 says three runtime dependencies; pyproject declares "
                        f"{len(project['dependencies'])}")
    if _pyproject()["build-system"]["build-backend"] != "hatchling.build":
        problems.append("pyproject no longer builds with hatchling")
    ruff = _pyproject()["tool"]["ruff"]
    if (ruff["line-length"], ruff["target-version"]) != (100, "py311"):
        problems.append("pyproject's ruff settings are not the ones SPEC 2 states")
    if _pyproject()["tool"]["pytest"]["ini_options"].get("asyncio_mode") != "auto":
        problems.append("pyproject's asyncio_mode is not auto, as SPEC 2 states")
    if 'DOCKER = os.environ.get("RALPHD_DOCKER", "docker")' not in _file("src/ralphd/cli/main.py"):
        problems.append("cli/main.py no longer defines DOCKER as SPEC 2 quotes it")
    if "STREAM_LIMIT = 16 * 1024 * 1024" not in _file("src/ralphd/engine/runner.py"):
        problems.append("engine/runner.py's STREAM_LIMIT is not the 16 MiB SPEC 2 states")
    pins = _dockerfile_args()
    problems += [f"SPEC 2 does not state {arg}={pins.get(arg)}, the container recipe's pin"
                 for arg in ("PI_VERSION", "CODEX_VERSION", "DOCKER_VERSION",
                             "PLAYWRIGHT_CLI_VERSION") if f"{arg}={pins.get(arg)}" not in cited]
    if "python:3.12-slim-bookworm" not in _file("container/Dockerfile"):
        problems.append("container/Dockerfile's base is not the python:3.12-slim-bookworm SPEC 2 names")
    problems += [f"the hub bundle has no src/ralphd/cli/web/{name}"
                 for name in ("index.html", "app.js", "style.css")
                 if not (CODE_ROOT / "cli" / "web" / name).is_file()]
    return problems


def _module_map(corpus: Corpus) -> list[str]:
    rows = corpus.parsed_section(SPEC, "### 3.5 ", _module_rows)
    problems = [f"SPEC 3.5 lists {row}, which is not in the tree"
                for row in rows if not (REPO_ROOT / row).exists()]
    problems += [f"SPEC 3.5 lists {row} twice" for row in sorted(set(rows)) if rows.count(row) > 1]
    listed = set(rows)
    problems += [f"SPEC 3.5 does not list {path.relative_to(REPO_ROOT).as_posix()}"
                 for path in sorted(CODE_ROOT.rglob("*.py"))
                 if "__pycache__" not in path.parts
                 and path.relative_to(REPO_ROOT).as_posix() not in listed
                 # v1.0's isolated packages are mapped in docs/distributed.md, not SPEC.md
                 and not path.relative_to(CODE_ROOT).as_posix().startswith(("dist/", "testing/distfake/"))]
    return problems


def _testing(corpus: Corpus) -> list[str]:
    cited = corpus.parsed_section(SPEC, "## 14. ", _backticked)
    claims = corpus.parsed_section(SPEC, "## 14. ", _count_claims)
    problems = [f"SPEC 14 states a count ({claim}); counts belong to the collection"
                for claim in claims]
    problems += [f"SPEC 14 names the directory `{d}`, which is not in the tree"
                 for d in ("tests/unit/", "tests/component/<area>/", "tests/e2e/")
                 if d in cited and not (REPO_ROOT / d.split("<")[0]).is_dir()]
    problems += [f"SPEC 14 no longer names `{d}`" for d in ("tests/unit/", "tests/component/<area>/",
                                                           "tests/e2e/") if d not in cited]
    if not (REPO_ROOT / "tests" / "conftest.py").is_file():
        problems.append("tests/conftest.py, the suite's one conftest, is gone")
    return problems


_STUB_PATH = re.compile(r"tests/(?:stub-\w+|docker-hostpath-wrapper)/\w+")


def _tiers(corpus: Corpus) -> list[str]:
    cited = corpus.parsed_section(SPEC, "### 14.1 ", _backticked)
    modules = corpus.parsed_section(SPEC, "### 14.1 ", _modules_named)
    index = _test_modules()
    problems = [f"SPEC 14.1 names the module `{name}`, which no test directory has"
                for name in sorted(modules) if name not in index]
    declared = {m.split(":")[0] for m in _pyproject()["tool"]["pytest"]["ini_options"]["markers"]}
    problems += [f"SPEC 14.1 names the marker `{m}`, which pyproject does not declare"
                 for m in ("docker", "browser", "nightly") if m not in declared]
    problems += [f"SPEC 14.1 names the stub `{rel}`, which is not in the tree"
                 for rel in sorted(cited)
                 if _STUB_PATH.fullmatch(rel) and not (REPO_ROOT / rel).is_file()]
    problems += [f"SPEC 14.1 names `{rel}`, which is not in the tree"
                 for rel in sorted(cited)
                 if rel.startswith("tests/") and rel.endswith("/") and not (REPO_ROOT / rel).is_dir()]
    return problems


def _determinism(corpus: Corpus) -> list[str]:
    cited = corpus.parsed_section(SPEC, "### 14.2 ", _backticked)
    problems = [f"SPEC 14.2 names the stub `{rel}`, which is not in the tree"
                for rel in sorted(cited)
                if _STUB_PATH.fullmatch(rel) and not (REPO_ROOT / rel).is_file()]
    for name in ("tests/stub-pi/pi", "_wait_out_backoff", "_stub_attempts", "_run_iteration_once",
                 LIVE_ENGINE_KNOB, "live_engine_supervisor.py"):
        if name not in cited and not any(name in token for token in cited):
            problems.append(f"SPEC 14.2 no longer cites `{name}`")
    if "async def _wait_out_backoff" not in _file("src/ralphd/engine/loop.py") \
            and "def _wait_out_backoff" not in _file("src/ralphd/engine/loop.py"):
        problems.append("engine/loop.py has no _wait_out_backoff, the seam SPEC 14.2 names")
    if "def _stub_attempts" not in _tests_text():
        problems.append("no test helper _stub_attempts, which SPEC 14.2 names")
    if LIVE_ENGINE_KNOB not in _file("tests/stub-docker/docker"):
        problems.append("the stub docker has no live-engine knob, which SPEC 14.2 names")
    if not (REPO_ROOT / "tests" / "stub-docker" / "live_engine_supervisor.py").is_file():
        problems.append("tests/stub-docker/live_engine_supervisor.py is gone")
    return problems


def _invariants(corpus: Corpus) -> list[str]:
    refs = corpus.parsed_section(SPEC, "### 14.3 ", _guarded_refs)
    problems = [] if len(refs) >= 30 else [f"SPEC 14.3 cites {len(refs)} guards, far fewer than it did"]
    for rel, name in refs:
        if not (REPO_ROOT / rel).is_file():
            problems.append(f"SPEC 14.3 cites {rel}, which is not in the tree")
        elif name and not re.search(rf"def {re.escape(name)}", _file(rel)):
            problems.append(f"SPEC 14.3 cites {rel}::{name}, which the module does not define")
    return problems


def _running(corpus: Corpus) -> list[str]:
    selected = corpus.parsed_section(SPEC, "### 14.4 ", _selected_markers)
    declared = {m.split(":")[0] for m in _pyproject()["tool"]["pytest"]["ini_options"]["markers"]}
    options = _pyproject()["tool"]["pytest"]["ini_options"]
    problems = [f"SPEC 14.4 selects `-m {m}`, which pyproject does not declare"
                for m in sorted(selected - declared)]
    if options.get("testpaths") != ["tests"]:
        problems.append("pyproject's testpaths are not [\"tests\"], as SPEC 14.4 says")
    if options.get("asyncio_mode") != "auto":
        problems.append("pyproject's asyncio_mode is not auto, as SPEC 14.4 says")
    if "addopts" in options:
        problems.append("pyproject sets addopts, but SPEC 14.4 says there are none")
    problems += [f"SPEC 14.4 refers to {rel}, which is not in the tree"
                 for rel in ("docs/ci.md", "docs/testing.md") if not (REPO_ROOT / rel).is_file()]
    return problems


def _deferred(corpus: Corpus) -> list[str]:
    problems = _cites(corpus, "## 15. ", (
        "--api-bind", "--api-token", "llm-wiring.json", "env-wiring.json", "--forward-env",
        "--llm-env", "AgentRunner"), _code)
    # what is built stops at what the section says: one runner per harness, no more runtimes
    problems += _runtimes(corpus, "## 15. ")
    runners = _runner_classes()
    if set(runners) != set(_harnesses()) or len(set(runners.values())) != len(runners):
        problems.append(f"the harnesses {list(_harnesses())} do not each get an AgentRunner of "
                        f"their own ({ {h: c.__name__ for h, c in runners.items()} })")
    problems += _cites(corpus, "## 15. ", tuple(c.__name__ for c in runners.values()), _code)
    dispatch = re.search(r"self\._runners: dict\[str, AgentRunner\] = \{(.*?)\n        \}",
                         _file("src/ralphd/engine/loop.py"), re.S)
    problems += [f"the engine's runner map has no entry for the harness {name}"
                 for name in _harnesses()
                 if not dispatch or f'"{name}":' not in dispatch.group(1)]
    # nothing isolates an iteration in a PID namespace, and the API serves no TLS
    problems += [f"SPEC 15 defers {what}, but the package uses `{token}`"
                 for what, token in (("PID-namespace isolation", "CLONE_NEWPID"),
                                     ("PID-namespace isolation", "unshare("),
                                     ("TLS for the API", "load_cert_chain"))
                 if token in _code()]
    from ralphd.cli.main import build_parser
    start = next(action for action in build_parser()._actions
                 if getattr(action, "choices", None) and "start" in action.choices)
    start_options = {opt for action in start.choices["start"]._actions
                     for opt in action.option_strings}
    problems += [f"SPEC 15 defers named env-wiring profiles, but `start` takes `{opt}`"
                 for opt in sorted(start_options) if re.search(r"env-profile|wiring", opt)]
    if "--forward-env" not in start_options:
        problems.append("`start` has no --forward-env, the per-run wiring SPEC 15 describes")
    if not (CODE_ROOT / "engine" / "privsep.py").is_file():
        problems.append("SPEC 15 leans on the uid boundary, and engine/privsep.py is gone")
    publishers = ("docker push", "twine upload", "hatch publish", "flit publish", "uv publish")
    ci_text = "\n".join(_file(rel) for rel in ("Jenkinsfile", *sorted(
        p.relative_to(REPO_ROOT).as_posix() for p in (REPO_ROOT / "ci").glob("*.sh"))))
    problems += [f"SPEC 15 says nothing publishes an image or a wheel, but CI runs `{cmd}`"
                 for cmd in publishers if cmd in ci_text]
    return problems


def _open_questions(corpus: Corpus) -> list[str]:
    problems = _cites(corpus, "## 16. ", (
        "_reset_infra_episode()", "costDerivedUSD", "costDerived", "ralphd.role",
        "RALPHD_SELF_CONTAINER_ID"), lambda: _code())
    numbers = corpus.parsed_section(SPEC, "## 16. ", _numbered_entries)
    if numbers != tuple(range(1, len(numbers) + 1)) or not numbers:
        problems.append(f"SPEC 16's questions are numbered {numbers}, not 1.. in order")
    return problems


def _answered(corpus: Corpus) -> list[str]:
    problems = _cites(corpus, "## 17. ", (
        "select_patches", "--only", "--ignore-conflicts", "suggestions.diff", "host.json"), _code)
    numbers = corpus.parsed_section(SPEC, "## 17. ", _numbered_entries)
    if numbers != tuple(range(1, len(numbers) + 1)) or not numbers:
        problems.append(f"SPEC 17's entries are numbered {numbers}, not 1.. in order")
    # the retired duration bound is a comment in faults.py and no longer a constant
    if re.search(r"^ABORTED_STREAM_MAX_DURATION_S\s*[:=]", _file("src/ralphd/engine/faults.py"), re.M):
        problems.append("faults.py defines ABORTED_STREAM_MAX_DURATION_S, which SPEC 17 says is retired")
    return problems


# --------------------------------------------------------------------------
# the clauses, and a planted drift for each
# --------------------------------------------------------------------------

def _drift(heading: str, old: str, new: str):
    return lambda c: c.drifted(SPEC, within(heading, lambda body: body.replace(old, new)))


WHY = Clause("spec-1.why-cites-names-the-code-has", (SPEC,), _why,
             _drift("## 1. ", "classify_fault", "classify_gone"))
STACK = Clause("spec-2.stack-states-what-the-project-declares", (SPEC,), _stack,
               _drift("## 2. ", "1.10.0", "1.10.1"))
MODULE_MAP = Clause("spec-3.5.module-map-lists-every-module", (SPEC,), _module_map,
                    _drift("### 3.5 ", "`src/ralphd/engine/ladder.py`", "`src/ralphd/engine/ladder_x.py`"))
TESTING = Clause("spec-14.testing-states-layers-and-no-counts", (SPEC,), _testing,
                 lambda c: c.drifted(SPEC, within("## 14. ", lambda body: body.replace(
                     "One `conftest.py`", "103 `test_*.py` modules and one `conftest.py`", 1))))
TIERS = Clause("spec-14.1.tiers-name-modules-and-markers-that-exist", (SPEC,), _tiers,
               _drift("### 14.1 ", "`test_docker_sibling_e2e.py`", "`test_docker_sibling_gone.py`"))
DETERMINISM = Clause("spec-14.2.determinism-names-the-seams-the-tests-use", (SPEC,), _determinism,
                     _drift("### 14.2 ", "`_wait_out_backoff`", "`_wait_out_gone`"))
INVARIANTS = Clause("spec-14.3.invariants-cite-guards-that-exist", (SPEC,), _invariants,
                    _drift("### 14.3 ", "::test_no_duplicate_merge_implementation",
                           "::test_no_duplicate_merge_gone"))
RUNNING = Clause("spec-14.4.running-selects-declared-markers", (SPEC,), _running,
                 _drift("### 14.4 ", "pytest -m nightly", "pytest -m weekly"))
DEFERRED = Clause("spec-15.deferred-cites-names-the-code-has", (SPEC,), _deferred,
                  _drift("## 15. ",
                         "beyond the `pi`, `claude-code` and `codex` harnesses** (opencode,",
                         "beyond the `pi` harnesses** (Claude Code, Codex, opencode,"))
OPEN = Clause("spec-16.open-questions-cite-names-the-code-has", (SPEC,), _open_questions,
              _drift("## 16. ", "costDerivedUSD", "costDerivedGone"))
ANSWERED = Clause("spec-17.answered-questions-cite-names-the-code-has", (SPEC,), _answered,
                  _drift("## 17. ", "select_patches", "select_gone"))

CLAUSES = [WHY, STACK, MODULE_MAP, TESTING, TIERS, DETERMINISM, INVARIANTS, RUNNING, DEFERRED,
           OPEN, ANSWERED]


@pytest.mark.parametrize("clause", [
    pytest.param(WHY, id=WHY.id, marks=covers("SPEC §1")),
    pytest.param(STACK, id=STACK.id, marks=covers("SPEC §2")),
    pytest.param(MODULE_MAP, id=MODULE_MAP.id, marks=covers("SPEC §3.5")),
    pytest.param(TESTING, id=TESTING.id, marks=covers("SPEC §14")),
    pytest.param(TIERS, id=TIERS.id, marks=covers("SPEC §14.1")),
    pytest.param(DETERMINISM, id=DETERMINISM.id, marks=covers("SPEC §14.2")),
    pytest.param(INVARIANTS, id=INVARIANTS.id, marks=covers("SPEC §14.3")),
    pytest.param(RUNNING, id=RUNNING.id, marks=covers("SPEC §14.4")),
    pytest.param(DEFERRED, id=DEFERRED.id, marks=covers("SPEC §15")),
    pytest.param(OPEN, id=OPEN.id, marks=covers("SPEC §16")),
    pytest.param(ANSWERED, id=ANSWERED.id, marks=covers("SPEC §17")),
])
def test_the_spec_section_says_what_the_tree_holds(clause, corpus):
    assert_clause(clause, corpus)


def test_a_drifted_section_fails_naming_the_clause(corpus):
    """Each clause's planted drift, served from an edited copy of SPEC.md, fails with a message
    that names the clause."""
    assert not drift_failures(CLAUSES, corpus)


def test_each_section_is_read_and_parsed_once(corpus):
    """Every clause runs twice on the session corpus: SPEC.md is read from disk once and each
    section's parses run once, however many clauses ask."""
    assert not repeated_work(CLAUSES, corpus)

