"""Task 043d (#22): SPEC.md's state, API, hub and deferred sections *are* the code.

Task 043c derived SPEC's section 10 tables from `cli.main.build_parser`. This is
the same treatment for everything else this wave changed, section by section:

  * 3.2's job-image block is the image modules' own vocabulary: the three tag
    namespaces, the `imageSource` and `imageStaleness.inputs` value sets,
    `doctor`'s staleness verdicts, the `host.json` record keys and every
    constant/function it points at come from `cli/image.py`, `cli/main.py` and
    `engine/state.py`;
  * 3.5's module map lists every module the package actually ships (the old one
    knew nothing of `cli/image.py` or `engine/pricing_aws.py`);
  * 5.1's run-dir tree holds every file `RunDir` puts in a run dir -- which now
    includes the last-good tasks cache;
  * 5.2's `status.json` table documents every field the engine writes into
    `status.json`, `model`/`modelRaw` included;
  * 5.3's read contract is the reader's own: the four `tasksSource` values come
    from four real reads of a real run dir, and the cache file name, the re-read
    budget and the `{tasksStale,tasksSource}` field names come from the module;
  * 6.2/6.7/7.1's key lists are `ralphctl`'s own (`_CONFIG_KEYS`,
    `_TEMPLATE_SCALAR_FIELDS`, `resolve_profile`), and so is 3.3's host-layout
    comment naming what `config.yaml` may hold (task 043, #52: it is the third
    place the registry-wide key set is written down, and the one that had
    already drifted);
  * 8.6's strategy values and rate-table facts come from `config.PRICE_STRATEGIES`
    and `engine/pricing_aws.py`, and every `cost*` marker the runner writes has to
    be documented somewhere in the spec;
  * 9.2's endpoint table is the FastAPI app's own route set, both directions;
  * 11's hub sections name every `/api/runs/<id>/<sub>` the hub serves, and
    11.2/11.3's approach cell is what the hub's own rows render for the three
    cases the shared formatter has (ceiling known, no ceiling, no approach yet);
  * 15 defers nothing the code now does.

Every check is paired with a test showing it fails on the wording it replaced, so
none of them is a tautology over prose somebody may later reflow.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SPEC = REPO_ROOT / "SPEC.md"
SRC = REPO_ROOT / "src" / "ralphd"
ENGINE_DIR = SRC / "engine"
CLI_DIR = SRC / "cli"

COUNT_WORDS = {5: "five", 6: "six", 7: "seven", 8: "eight", 9: "nine",
               10: "ten", 11: "eleven", 12: "twelve"}
# Small counts live apart from COUNT_WORDS on purpose: 6.2's key-count check
# flags *any* number word it finds in the paragraph, and that paragraph legitimately
# says "three answers to one question" about the image keys.
SMALL_COUNTS = {2: "two", 3: "three", 4: "four"}


def _spec_section(heading: str) -> str:
    """One SPEC section, heading line included; `####` blocks stay inside it."""
    lines = SPEC.read_text().splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(heading))
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].startswith("#") and not lines[i].startswith("####"):
            end = i
            break
    return "\n".join(lines[start:end])


def _table_rows(section: str) -> list[list[str]]:
    rows = []
    for line in section.splitlines():
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if not cells or set(cells[0]) <= set("-: "):
            continue
        rows.append(cells)
    return rows


def _without(section: str, needle: str) -> str:
    """The section with every line mentioning `needle` removed -- the shape of
    the wording that predates a correction. Case-insensitive, so dropping
    "steering" drops a "Steering form" heading too."""
    low = needle.lower()
    return "\n".join(line for line in section.splitlines()
                     if low not in line.lower())


# --------------------------------------------------------------------------
# 3.2: the job-image lifecycle, in the image modules' own vocabulary
#
# The block is prose about a mechanism whose every noun is a constant somewhere
# in `cli/image.py`, `cli/main.py` or `engine/state.py` -- and none of those
# nouns is a bare backticked `snake_case` word, so `conformance/test_name_claims.py`'s
# identifier scan cannot see a single one of them. These checks read the code.
# --------------------------------------------------------------------------

JOB_IMAGE_HEADING = "#### The job image"


def _job_image_block(section: str) -> str:
    """SPEC 3.2's `#### The job image` block, heading line included."""
    start = section.find(JOB_IMAGE_HEADING)
    if start < 0:
        return ""
    rest = section[start + len(JOB_IMAGE_HEADING):]
    end = rest.find("\n#### ")
    return JOB_IMAGE_HEADING + (rest if end < 0 else rest[:end])


def _flat(text: str) -> str:
    """One line, so a check never depends on where the prose wraps."""
    return re.sub(r"\s+", " ", text)


def _pipe_lists(flat: str) -> list[set[str]]:
    """Every ``a` \\| `b` \\| `c`` enumeration in the block, as value sets."""
    token = r"`[a-z][a-z0-9-]*`"
    return [set(re.findall(r"`([a-z][a-z0-9-]*)`", m.group(0)))
            for m in re.finditer(rf"{token}(?:\s*\\\|\s*{token})+", flat)]


def _image_modules() -> dict:
    from ralphd.cli import image as image_mod
    from ralphd.cli import main as cli
    from ralphd.engine import state
    return {"cli/image.py": image_mod, "cli/main.py": cli,
            "engine/state.py": state}


def _prefixed_values(module, prefix: str) -> set[str]:
    """A vocabulary declared as `PREFIX_* = "value"` module constants."""
    return {v for name, v in vars(module).items()
            if name.startswith(prefix) and isinstance(v, str)}


def _job_image_problems(section: str) -> list[str]:
    from ralphd.cli import image as image_mod
    from ralphd.cli import main as cli
    from ralphd.engine.state import IMAGE_RECORD_KEYS

    block = _job_image_block(section)
    if not block:
        return [f"3.2 has no {JOB_IMAGE_HEADING!r} block"]
    flat = _flat(block)
    problems: list[str] = []

    # -- the three tag namespaces, and only those three
    repos = {image_mod.IMAGE_REPO, image_mod.BASE_REPO, image_mod.DERIVED_REPO}
    rows = [cells for cells in _table_rows(block) if cells[0].startswith("`")]
    refs = {cells[0].strip("` ") for cells in rows}
    documented = {ref.split(":")[0] for ref in refs}
    problems += [f"3.2's table has no row for the {repo}:<hash> namespace"
                 for repo in sorted(repos - documented)]
    problems += [f"3.2's table invents the tag namespace {extra}"
                 for extra in sorted(documented - repos)]
    problems += [f"3.2's table row {ref} is not spelled <repo>:<hash>"
                 for ref in sorted(refs) if not ref.endswith(":<hash>")]
    counted = re.search(r"(\w+) tag namespaces", flat)
    if not counted:
        problems.append("3.2 no longer counts the tag namespaces")
    elif counted.group(1).lower() != SMALL_COUNTS.get(len(repos)):
        problems.append(f"3.2 says there are {counted.group(1)} tag namespaces, "
                        f"the code has {len(repos)}")

    # -- what the default tag hashes over is IMAGE_INPUTS
    default = [cells for cells in rows
               if cells[0].strip("` ").startswith(f"{image_mod.IMAGE_REPO}:")]
    if default:
        covers = default[0][-1]
        problems += [f"3.2's {image_mod.IMAGE_REPO}:<hash> row does not name the "
                     f"image input {entry}"
                     for entry in image_mod.IMAGE_INPUTS if entry not in covers]
        if "IMAGE_INPUTS" not in covers:
            problems.append("3.2's default row does not point at IMAGE_INPUTS")

    # -- the imageSource and imageStaleness.inputs vocabularies, in full
    lists = _pipe_lists(flat)
    vocabularies = {
        "imageSource": _prefixed_values(cli, "IMAGE_SOURCE_"),
        "imageStaleness.inputs": _prefixed_values(image_mod, "INPUTS_"),
    }
    for label, values in vocabularies.items():
        if f"`{label}`" not in flat and label not in flat:
            problems.append(f"3.2 does not name {label}")
        if values not in lists:
            problems.append(f"3.2 does not enumerate {label} as "
                            f"{sorted(values)} (found {[sorted(x) for x in lists]})")

    # -- doctor's staleness verdicts, counted and named
    verdicts = set(cli.IMAGE_STALENESS_VERDICTS)
    reported = re.search(r"doctor` reports (.*?)(?:\u2014|\.)", flat)
    if not reported:
        problems.append("3.2 no longer says what doctor reports")
    else:
        named = set(re.findall(r"`([a-z]+)`", reported.group(1)))
        if named != verdicts:
            problems.append(f"3.2 says doctor reports {sorted(named)}, the code "
                            f"has {sorted(verdicts)}")
    answers = re.search(r"Staleness has (\w+) answers", flat)
    if not answers:
        problems.append("3.2 no longer counts the staleness answers")
    elif answers.group(1).lower() != SMALL_COUNTS.get(len(verdicts)):
        problems.append(f"3.2 promises {answers.group(1)} staleness answers, the "
                        f"code has {len(verdicts)}")

    # -- the host.json record `resume` reproduces the image from
    problems += [f"3.2 does not name the host.json record key {key}"
                 for key in IMAGE_RECORD_KEYS if f"`{key}`" not in flat]
    if image_mod.PACKAGED_DIR_NAME not in flat:
        problems.append("3.2 does not name the packaged-inputs directory "
                        f"{image_mod.PACKAGED_DIR_NAME}")

    # -- every constant and function it points at exists
    modules = _image_modules()
    spans = re.findall(r"`([^`]+)`", flat)
    for span in spans:
        for name in re.findall(r"\b([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)\b", span):
            if not any(hasattr(mod, name) for mod in modules.values()):
                problems.append(f"3.2 names the constant {name}, which "
                                f"{'/'.join(modules)} do not define")
        for name in re.findall(r"\b([a-z_][a-z0-9_]+)\(\)", span):
            if not any(callable(getattr(mod, name, None))
                       for mod in modules.values()):
                problems.append(f"3.2 names the function {name}(), which "
                                f"{'/'.join(modules)} do not define")
    return problems


def test_the_job_image_block_is_the_image_modules_own_vocabulary():
    from ralphd.cli import image as image_mod
    from ralphd.cli import main as cli
    # the vocabularies exist as constants, so the check below reads code
    assert len(_prefixed_values(cli, "IMAGE_SOURCE_")) == 6
    assert len(_prefixed_values(image_mod, "INPUTS_")) == 3
    assert len(cli.IMAGE_STALENESS_VERDICTS) == 4
    problems = _job_image_problems(_spec_section("### 3.2"))
    assert not problems, f"SPEC.md 3.2 misstates the job image: {problems}"


def test_the_job_image_check_reads_the_code_not_only_the_prose(monkeypatch):
    """A seventh `imageSource` in the code fails the spec until it is written up."""
    from ralphd.cli import main as cli
    monkeypatch.setattr(cli, "IMAGE_SOURCE_GUESSED", "guessed", raising=False)
    assert _job_image_problems(_spec_section("### 3.2"))


# Each mutation is a wording SPEC.md could plausibly carry (and, for the first
# five, one it did carry before task 043d) -- the block's own facts, changed.
JOB_IMAGE_MUTATIONS = {
    "block deleted": lambda s: s.replace(JOB_IMAGE_HEADING, "#### Other"),
    "derived namespace renamed":
        lambda s: s.replace("ralphd-derived:", "ralphd-layered:"),
    "base namespace renamed":
        lambda s: s.replace("ralphd-base:", "ralphd-basis:"),
    "tag namespaces miscounted": lambda s: s.replace("Three tag", "Two tag"),
    "image inputs incomplete":
        lambda s: s.replace(", `src/ralphd/`", ""),
    "imageSource vocabulary guessed":
        lambda s: re.sub(r"`pinned`.*?`default`",
                         r"`pinned` \\| `cached` \\| `built` \\| `guessed`", s,
                         flags=re.DOTALL),
    "staleness reduced to two answers":
        lambda s: re.sub(r"`fresh`.*?`unknowable`", "`fresh` or `stale`", s,
                         flags=re.DOTALL),
    "inputs kinds renamed":
        lambda s: re.sub(r"`checkout`.*?`none`", r"`repo` \\| `wheel`", s,
                         flags=re.DOTALL),
    "record key dropped":
        lambda s: s.replace("/`imageDockerfile`", ""),
    "hashing function misnamed":
        lambda s: s.replace("hash_image_inputs()", "hash_image_input()"),
    "recipe function misnamed":
        lambda s: s.replace("render_derived_dockerfile()", "render_dockerfile()"),
}


@pytest.mark.parametrize("label", sorted(JOB_IMAGE_MUTATIONS))
def test_the_job_image_check_would_catch_the_wording_it_replaced(label):
    section = _spec_section("### 3.2")
    mutated = JOB_IMAGE_MUTATIONS[label](section)
    assert mutated != section, f"mutation {label!r} changed nothing"
    assert _job_image_problems(mutated), f"3.2 check survives {label}"


# --------------------------------------------------------------------------
# 3.5: the module map is the package's own module list
# --------------------------------------------------------------------------

def _shipped_modules() -> set[str]:
    """Every shipped source file, as the map spells them (`engine/state.py`)."""
    names = set()
    for path in sorted(SRC.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        if path.suffix not in (".py", ".js", ".css", ".html", ".md"):
            continue
        rel = str(path.relative_to(SRC))
        if rel.startswith(("dist/", "testing/distfake/")):
            continue  # v1.0's isolated packages are mapped in docs/distributed.md, not SPEC.md
        names.add(rel)
    return names


def _module_map_problems(section: str, modules: set[str]) -> list[str]:
    documented = set()
    for cells in _table_rows(section):
        for path in re.findall(r"`src/ralphd/([A-Za-z0-9_/{},.-]+)`", cells[0]):
            # `{cli,engine}/__init__.py` is one row for two real files
            brace = re.match(r"\{([A-Za-z,]+)\}/(.+)", path)
            if brace:
                documented |= {f"{part}/{brace.group(2)}"
                               for part in brace.group(1).split(",")}
            else:
                documented.add(path)
    problems = [f"module map has no row for {m}" for m in sorted(modules - documented)]
    problems += [f"module map names {m}, which the package does not ship"
                 for m in sorted(documented - modules)]
    return problems


def test_the_module_map_is_the_packages_own_module_list():
    modules = _shipped_modules()
    assert "engine/state.py" in modules and "cli/web/app.js" in modules
    problems = _module_map_problems(_spec_section("### 3.5"), modules)
    assert not problems, f"SPEC.md 3.5 disagrees with src/ralphd: {problems}"


def test_the_module_map_check_would_catch_the_missing_v06_modules():
    modules = _shipped_modules()
    section = _spec_section("### 3.5")
    for module in ("cli/image.py", "engine/pricing_aws.py"):
        assert module in modules
        assert _module_map_problems(_without(section, module), modules), module
    invented = section + "\n| `src/ralphd/engine/nonexistent_module.py` | queues jobs |"
    assert _module_map_problems(invented, modules)


# --------------------------------------------------------------------------
# 5.1: the run-dir tree is the run dir
# --------------------------------------------------------------------------

def _tree_names(section: str) -> set[str]:
    block = re.search(r"```\n~/\.ralphd/runs/<run-id>/(.*?)```", section, re.DOTALL)
    assert block, "SPEC.md 5.1 no longer draws the run-dir tree"
    names = set()
    for line in block.group(1).splitlines():
        entry = re.match(r"^[\u2502\u251c\u2514\u2500\s]+([^\s#]+)", line)
        if not entry:
            continue
        name = entry.group(1).split("#")[0]
        if name and not name.endswith("/"):
            names.add(name)
    return names


def _run_dir_files(root: Path) -> set[str]:
    from ralphd.engine.state import (
        HOST_FILE,
        OPERATOR_TERMINATION_FILE,
        TASKS_LAST_GOOD_NAME,
        RunDir,
    )
    run = RunDir(root=root)
    names = set()
    for attr in dir(type(run)):
        if attr.startswith("_") or not isinstance(
                getattr(type(run), attr, None), property):
            continue
        value = getattr(run, attr)
        if isinstance(value, Path) and value.parent == run.root and value.suffix:
            names.add(value.name)
    return names | {HOST_FILE, OPERATOR_TERMINATION_FILE, TASKS_LAST_GOOD_NAME,
                    "events.jsonl"}


def test_the_spec_run_dir_tree_lists_every_file_the_run_dir_holds(tmp_path):
    documented = _tree_names(_spec_section("### 5.1"))
    missing = sorted(_run_dir_files(tmp_path) - documented)
    assert not missing, (
        f"SPEC.md 5.1's run-dir tree omits files the engine writes: {missing}")


def test_the_run_dir_tree_check_would_catch_the_missing_tasks_cache(tmp_path):
    from ralphd.engine.state import TASKS_LAST_GOOD_NAME
    old = _without(_spec_section("### 5.1"), TASKS_LAST_GOOD_NAME)
    assert TASKS_LAST_GOOD_NAME in _run_dir_files(tmp_path) - _tree_names(old)


# --------------------------------------------------------------------------
# 5.2: every status.json field the engine writes
# --------------------------------------------------------------------------

def _status_fields_written() -> set[str]:
    """Field names the engine puts into `status.json`.

    Two spellings, because the engine uses both: keyword arguments to
    `update_status()`, and a `patch` dict built up and splatted into it (which is
    how `model`/`modelRaw` are written -- an ast walk over keywords alone misses
    exactly this wave's fields).
    """
    fields: set[str] = set()
    for path in sorted(ENGINE_DIR.glob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "update_status"):
                fields |= {kw.arg for kw in node.keywords if kw.arg}
                for arg in node.args:
                    if isinstance(arg, ast.Dict):
                        fields |= {k.value for k in arg.keys
                                   if isinstance(k, ast.Constant)}
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if (isinstance(target, ast.Subscript)
                            and isinstance(target.value, ast.Name)
                            and target.value.id.endswith("patch")
                            and isinstance(target.slice, ast.Constant)
                            and isinstance(target.slice.value, str)):
                        fields.add(target.slice.value)
    return fields


def _undocumented_status_fields(section: str, fields: set[str]) -> list[str]:
    return sorted(f for f in fields
                  if f"`{f}`" not in section and f'"{f}"' not in section)


def test_every_status_field_the_engine_writes_is_in_the_spec_table():
    fields = _status_fields_written()
    assert len(fields) >= 25, sorted(fields)
    problems = _undocumented_status_fields(_spec_section("### 5.2"), fields)
    assert not problems, (
        f"SPEC.md 5.2 omits status.json fields the engine writes: {problems}")


def test_the_status_field_check_would_catch_the_missing_model_fields():
    fields = _status_fields_written()
    section = _spec_section("### 5.2")
    for field in ("model", "modelRaw", "maxApproaches"):
        assert field in fields, sorted(fields)
        # both spellings, since the section carries a worked JSON example too
        assert _undocumented_status_fields(
            _without(_without(section, f"`{field}`"), f'"{field}"'), fields)


# --------------------------------------------------------------------------
# 5.3: the hardened tasks read, described by the reader itself
# --------------------------------------------------------------------------

@pytest.fixture
def four_reads(tmp_path):
    """`{tasksSource: TasksRead}` for all four cases, from real run dirs."""
    from ralphd.engine.state import read_tasks_doc
    reads = {}
    absent = tmp_path / "absent"
    absent.mkdir()
    reads["absent"] = read_tasks_doc(absent, attempts=1, delay=0)

    good = tmp_path / "good"
    good.mkdir()
    plan = {"version": 1, "tasks": [{"id": "001", "status": "completed"}]}
    (good / "tasks.json").write_text(json.dumps(plan))
    reads["file"] = read_tasks_doc(good, attempts=1, delay=0)
    (good / "tasks.json").write_text('{"version": 1, "tas')
    reads["last-good"] = read_tasks_doc(good, attempts=1, delay=0)

    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "tasks.json").write_text("{ nope")
    reads["unreadable"] = read_tasks_doc(broken, attempts=1, delay=0)
    return reads


def _read_contract_problems(section: str, reads: dict) -> list[str]:
    from ralphd.engine.state import TASKS_LAST_GOOD_NAME, TASKS_READ_ATTEMPTS
    problems = []
    for source, read in reads.items():
        if f"`{source}`" not in section:
            problems.append(f"5.3 does not name the tasksSource `{source}`")
        row = [cells for cells in _table_rows(section)
               if cells[0] == f"`{source}`"]
        if not row:
            problems.append(f"5.3 has no row for `{source}`")
            continue
        claimed = row[0][-1].strip("` ")
        if claimed != str(read.stale).lower():
            problems.append(
                f"5.3 says `{source}` is stale={claimed}, the reader says "
                f"{str(read.stale).lower()}")
    for name in ("tasksStale", "tasksSource"):
        if f"`{name}`" not in section:
            problems.append(f"5.3 does not name the contract field `{name}`")
    if TASKS_LAST_GOOD_NAME not in section:
        problems.append(f"5.3 does not name the cache file {TASKS_LAST_GOOD_NAME}")
    if "`TASKS_READ_ATTEMPTS`" not in section:
        problems.append("5.3 does not point at the re-read budget constant")
    assert TASKS_READ_ATTEMPTS >= 2  # a bounded re-read is the whole mechanism
    return problems


def test_the_tasks_read_section_is_the_readers_own_contract(four_reads):
    assert set(four_reads) == {"absent", "file", "last-good", "unreadable"}
    assert [r.source for r in four_reads.values()] == list(four_reads)
    problems = _read_contract_problems(_spec_section("### 5.3"), four_reads)
    assert not problems, f"SPEC.md 5.3 misstates the tasks read: {problems}"


def test_the_tasks_read_check_would_catch_the_old_silence(four_reads):
    """Before this wave 5.3 described the file and not the read at all."""
    section = _spec_section("### 5.3")
    old = section.split("**Reading it")[0]
    problems = _read_contract_problems(old, four_reads)
    assert len(problems) >= 6, problems
    # and it is not vacuous: a single wrong staleness claim is caught too
    flipped = section.replace("| `last-good` | it would not parse; this is the "
                              "last payload that did | `true` |",
                              "| `last-good` | it would not parse; this is the "
                              "last payload that did | `false` |")
    assert _read_contract_problems(flipped, four_reads)


def test_the_last_good_cache_is_never_written_on_the_happy_path(tmp_path):
    """5.3's load-bearing claim, checked rather than trusted."""
    from ralphd.engine.state import TASKS_LAST_GOOD_NAME, read_tasks_doc
    (tmp_path / "tasks.json").write_text('{"version": 1, "tasks": []}')
    read_tasks_doc(tmp_path, attempts=1, delay=0)
    assert not (tmp_path / TASKS_LAST_GOOD_NAME).exists()
    (tmp_path / "tasks.json").write_text("{ half")
    read_tasks_doc(tmp_path, attempts=1, delay=0)
    assert (tmp_path / TASKS_LAST_GOOD_NAME).exists()


# --------------------------------------------------------------------------
# 6.2 / 6.7 / 7.1: the key lists are the CLI's own
# --------------------------------------------------------------------------

def _registry_keys() -> set[str]:
    from ralphd.cli.main import _CONFIG_KEYS
    return set(_CONFIG_KEYS)


def _registry_layer_problems(text: str, keys: set[str]) -> list[str]:
    problems = [f"the registry-layer key list omits `{k}`"
                for k in sorted(keys) if f"`{k}`" not in text]
    want = COUNT_WORDS[len(keys)]
    for word in re.findall(r"\b([a-z]+)\b", text):
        if word in COUNT_WORDS.values() and word != want:
            problems.append(f"spelled count {word!r}, there are {len(keys)}")
    return problems


@pytest.mark.parametrize("heading", ["### 6.2", "### 10.2"])
def test_the_registry_layer_lists_config_sets_own_keys(heading):
    keys = _registry_keys()
    section = _spec_section(heading)
    para = [p for p in section.split("\n\n")
            if "registry" in p and ("config.yaml" in p or "config set" in p)]
    assert para, f"{heading} no longer describes the registry layer"
    problems = []
    for block in para:
        if all(f"`{k}`" in block for k in ("on_complete", "network")):
            problems += _registry_layer_problems(block, keys)
    assert not problems, f"SPEC.md {heading}: {problems}"


def test_the_registry_layer_check_would_catch_the_six_key_claim():
    keys = _registry_keys()
    old = ("only for the six keys that have one: `image`, `on_complete`, "
           "`network`, `auto_resume`, `default_llm_profile` and "
           "`price_strategy`")
    problems = _registry_layer_problems(old, keys)
    assert "the registry-layer key list omits `base_image`" in problems
    assert "the registry-layer key list omits `dockerfile`" in problems
    assert any("spelled count 'six'" in p for p in problems), problems


# ---- 3.3: the host-layout tree names the same keys, and only those --------

def _tree_config_keys_from(section: str) -> set[str]:
    """The key names 3.3's tree comment attributes to `config.yaml`.

    The comment is a claim about the same set `_CONFIG_KEYS` holds, so it is
    read rather than eyeballed: everything between the entry's first `:` and
    the ` plus ` that introduces the nested `pricing:` map (which `config set`
    cannot write, so it is deliberately not a `_CONFIG_KEYS` member) is a
    comma-separated list of bare key names.
    """
    lines = section.splitlines()
    start = next(i for i, ln in enumerate(lines) if "config.yaml" in ln)
    block = [lines[start].split("#", 1)[1]]
    for ln in lines[start + 1:]:
        body = ln.split("#", 1)
        if len(body) != 2 or body[0].strip() not in ("\u2502", "|"):
            break
        block.append(body[1])
    text = " ".join(part.strip() for part in block)
    listed = text.split(" plus ", 1)[0].split(":", 1)[1]
    names = [n.strip() for n in listed.split(",") if n.strip()]
    bad = [n for n in names if not re.fullmatch(r"[a-z_]+", n)]
    assert not bad, (
        "SPEC.md 3.3's config.yaml comment is no longer a plain "
        f"comma-separated key list (unparsable items: {bad})")
    return set(names)


def _tree_config_keys() -> set[str]:
    return _tree_config_keys_from(_spec_section("### 3.3"))


def test_the_host_layout_tree_names_config_sets_own_keys():
    assert _tree_config_keys() == _registry_keys(), (
        "SPEC.md 3.3's `config.yaml` comment is not `_CONFIG_KEYS`")


def test_the_host_layout_tree_check_would_catch_the_drifted_comment():
    """Three mutations, because the claim can fail in three directions.

    The pre-#52 comment is the real one: it named five of the keys and had
    already drifted, since `config set` had accepted `price_strategy`,
    `base_image` and `dockerfile` since v0.6 and the tree never said so.
    """
    keys = _registry_keys()
    old = ("### 3.3\n\n```\n"
           "\u251c\u2500\u2500 config.yaml   # registry-wide defaults: image, network, "
           "on_complete,\n"
           "\u2502                 #   default_llm_profile, auto_resume\n"
           "```\n")
    documented = _tree_config_keys_from(old)
    assert documented != keys
    assert {"price_strategy", "base_image", "dockerfile", "model",
            "model_strategy"} - documented
    # a key dropped from today's comment fails...
    section = _spec_section("### 3.3")
    dropped = section.replace("price_strategy, model,", "model,", 1)
    assert dropped != section
    assert _tree_config_keys_from(dropped) != keys
    # ...and so does an invented one, so the comment cannot be "made true" by
    # listing a key `config set` would refuse.
    invented = section.replace("price_strategy, model,", "price_strategy, model, api_token,", 1)
    assert invented != section
    assert _tree_config_keys_from(invented) != keys


def test_the_template_scalar_list_is_the_clis_own_field_set():
    from ralphd.cli.main import _TEMPLATE_SCALAR_FIELDS, IMAGE_SUPPLY_KEYS
    keys = set(_TEMPLATE_SCALAR_FIELDS) | set(IMAGE_SUPPLY_KEYS)
    section = _spec_section("### 6.7")
    missing = sorted(k for k in keys if f"`{k}`" not in section)
    assert not missing, (
        f"SPEC.md 6.7's template `job.yaml` key list omits: {missing}")
    # the check is substantive: it would have caught this wave's additions
    for key in ("price_strategy", "base_image", "dockerfile"):
        assert key in keys
        assert f"`{key}`" not in _without(section, f"`{key}`")


def test_the_profile_key_table_is_resolve_profiles_own_keys(tmp_path):
    from ralphd.cli.llm_profiles import resolve_profile
    reg = tmp_path / "reg"
    (reg / "llm-profiles").mkdir(parents=True)
    (reg / "llm-profiles" / "p.yaml").write_text(
        "description: d\nmodel: m\nprice_strategy: aws\n")
    resolved = set(resolve_profile("p", reg, host_env={}))
    section = _spec_section("### 7.1")
    documented = {cells[0].strip("`") for cells in _table_rows(section)
                  if re.fullmatch(r"`[a-z_]+`", cells[0])}
    assert documented == resolved, (
        f"SPEC.md 7.1's key table is {sorted(documented)}, a resolved profile "
        f"is {sorted(resolved)}")
    assert "price_strategy" in resolved  # this wave's field


# --------------------------------------------------------------------------
# 8.6: the cost markers, the strategy values and the shipped table
# --------------------------------------------------------------------------

def _cost_markers() -> set[str]:
    """Every `cost*` key the runner writes into an iteration's usage."""
    src = (ENGINE_DIR / "runner.py").read_text()
    return set(re.findall(r'usage\["(cost[A-Za-z]+)"\]', src))


def test_every_cost_marker_the_runner_writes_is_documented():
    markers = _cost_markers()
    assert {"costZeroQuoted", "costFree"} <= markers, sorted(markers)
    spec = SPEC.read_text()
    missing = sorted(m for m in markers if f"`{m}`" not in spec)
    assert not missing, f"SPEC.md documents no cost marker {missing}"


def _price_strategy_problems(section: str) -> list[str]:
    from ralphd.engine import pricing_aws
    from ralphd.engine.config import DEFAULT_PRICE_STRATEGY, PRICE_STRATEGIES
    from ralphd.engine.pricing import NO_TABLE, OPERATOR_TABLE
    problems = []
    if "`price_strategy`" not in section:
        problems.append("8.6 does not name the price_strategy knob")
    for value in PRICE_STRATEGIES:
        if f'"{value}"' not in section and f"`{value}`" not in section:
            problems.append(f"8.6 does not name the strategy {value!r}")
    if f"`{DEFAULT_PRICE_STRATEGY}`" not in section:
        problems.append("8.6 does not name the default strategy")
    for name in ("TABLE_NAME", "STALE_AFTER_DAYS", "AS_OF",
                 "staleness()", "pricing_map()", "PricingChain",
                 "resolve_pricing()", "is_zero_quote()"):
        if name not in section:
            problems.append(f"8.6 does not point at `{name}`")
    if pricing_aws.AS_OF in section:
        problems.append("8.6 repeats the as-of date instead of naming AS_OF")
    if OPERATOR_TABLE not in section or NO_TABLE not in section:
        problems.append("8.6 does not word the price-table layers as the code does")
    return problems


def test_the_cost_section_describes_the_pricing_code_it_documents():
    problems = _price_strategy_problems(_spec_section("### 8.6"))
    assert not problems, f"SPEC.md 8.6: {problems}"


def test_the_cost_section_check_would_catch_the_pre_v06_wording():
    section = _spec_section("### 8.6")
    old = section
    for gone in ("price_strategy", "pricing_aws", "AS_OF", "PricingChain",
                 "resolve_pricing", "zero"):
        old = _without(old, gone)
    problems = _price_strategy_problems(old)
    assert len(problems) >= 5, problems
    # and a date pasted in instead of a pointer at the constant is caught
    from ralphd.engine import pricing_aws
    assert _price_strategy_problems(section + f"\nas of {pricing_aws.AS_OF}.")


def test_the_implausible_zero_rule_is_the_codes_own():
    """8.6's zero-quote rows, checked against `is_zero_quote` itself."""
    from ralphd.engine.state import cost_status, is_zero_quote
    quoted_zero = {"input": 32, "output": 18320, "cacheRead": 438945,
                   "cacheWrite": 48331, "totalTokens": 505628,
                   "costUSD": 0, "costPriced": True}
    assert is_zero_quote(quoted_zero)
    assert cost_status(quoted_zero) == "unknown"
    assert not is_zero_quote({"totalTokens": 0, "costUSD": 0})
    assert not is_zero_quote({**quoted_zero, "costFree": True})
    section = _spec_section("### 8.6")
    assert "declared" in section and "costFree" in section


# --------------------------------------------------------------------------
# 9.2: the endpoint table is the app's own route set
# --------------------------------------------------------------------------

def _api_routes() -> set[tuple[str, str]]:
    src = (ENGINE_DIR / "api.py").read_text()
    return {(m.group(1).upper(), re.sub(r"\{[^}]*\}", "{}", m.group(2)))
            for m in re.finditer(r'@app\.(get|post|put|patch|delete)\("([^"]+)"',
                                 src)}


def _documented_routes(section: str) -> set[tuple[str, str]]:
    routes = set()
    for cells in _table_rows(section):
        method = re.fullmatch(r"`([A-Z]+)`", cells[0])
        if not method or len(cells) < 2:
            continue
        for path in re.findall(r"`([^`]+)`", cells[1]):
            routes.add((method.group(1), re.sub(r"\{[^}]*\}", "{}", path)))
    return routes


def test_the_endpoint_table_is_the_apis_own_route_set():
    real, documented = _api_routes(), _documented_routes(_spec_section("### 9.2"))
    assert len(real) >= 30, sorted(real)
    assert not sorted(real - documented), (
        f"SPEC.md 9.2 omits routes the engine serves: {sorted(real - documented)}")
    assert not sorted(documented - real), (
        f"SPEC.md 9.2 documents routes that do not exist: "
        f"{sorted(documented - real)}")


def test_the_endpoint_table_check_is_substantive():
    real = _api_routes()
    section = _spec_section("### 9.2")
    assert _api_routes() - _documented_routes(_without(section, "/steering"))
    invented = section + "\n| `GET` | `/plan` | the plan |"
    assert _documented_routes(invented) - real


def test_the_status_route_guarantees_name_this_waves_defaults():
    """9.3's "absence is never a third case" list must cover the new fields."""
    section = _spec_section("### 9.3")
    for field in ("maxApproaches", "model", "modelRaw", "tasksStale"):
        assert f"`{field}`" in section, field


# --------------------------------------------------------------------------
# 11: the hub sections name every view the hub serves
# --------------------------------------------------------------------------

def _hub_sub_resources() -> set[str]:
    src = (CLI_DIR / "ui_server.py").read_text()
    return set(re.findall(r'segs\[3\] == "([a-z]+)"', src))


def _hub_section() -> str:
    return "\n".join(_spec_section(h) for h in
                     ("### 11.1", "### 11.2", "### 11.3", "### 11.4", "### 11.5"))


def _hub_problems(text: str, subs: set[str]) -> list[str]:
    lowered = text.lower()
    return [f"section 11 never mentions the {sub} view" for sub in sorted(subs)
            if sub not in lowered]


def test_section_11_mentions_every_view_the_hub_serves():
    subs = _hub_sub_resources()
    assert {"documents", "artifacts", "fault", "cost", "iterations",
            "steering"} <= subs, sorted(subs)
    problems = _hub_problems(_hub_section(), subs)
    assert not problems, f"SPEC.md section 11: {problems}"


@pytest.mark.parametrize("sub", ["documents", "artifacts", "fault", "cost",
                                 "steering"])
def test_the_hub_view_check_would_catch_an_undocumented_view(sub):
    assert _hub_problems(_without(_hub_section(), sub), {sub})


def test_the_run_detail_payload_shape_is_the_servers_own(tmp_path):
    """11.3 states the run payload's keys; `run_detail` decides them."""
    from ralphd.cli.ui_server import run_detail
    run = tmp_path / "runs" / "shape"
    run.mkdir(parents=True)
    (run / "status.json").write_text(json.dumps(
        {"runId": "shape", "state": "succeeded"}))
    payload = set(run_detail(tmp_path, "shape"))
    section = _spec_section("### 11.3")
    documented = set(re.findall(r"[a-zA-Z]+",
                                re.search(r"`\{(runId[^}]*)\}`", section).group(1)))
    assert documented == payload, (
        f"SPEC.md 11.3 states the payload as {sorted(documented)}, run_detail "
        f"returns {sorted(payload)}")
    assert "deletable" in payload  # task 031 (#19)


# --------------------------------------------------------------------------
# 11.2/11.3: the approach cell is `format_approach`'s own three renderings
#
# Task 043e (#22): 043d documented the denominator in both hub sections and
# nothing checked it -- the payload key is camelCase, so
# `conformance/test_name_claims.py`'s backticked-identifier scan cannot see it, and
# reverting either sentence to its pre-v0.6 bare "approach" wording left every
# SPEC-reading test green. These checks render the three cases through the hub
# itself and hold the prose against what came back.
# --------------------------------------------------------------------------

SERVER_RENDERED_MARK = "rendered by the server"

# (run id, approach, maxApproaches) -- the three cases `format_approach` has.
APPROACH_FIXTURE = (
    ("aaa-both-known", 2, 3),
    ("bbb-no-ceiling", 2, None),
    ("ccc-pre-approach", None, 3),
)


def _seed_approach_registry(registry: Path) -> None:
    for run_id, approach, max_approaches in APPROACH_FIXTURE:
        run = registry / "runs" / run_id
        run.mkdir(parents=True, exist_ok=True)
        doc = {"runId": run_id, "state": "failed", "approach": approach}
        if max_approaches is not None:  # a pre-v0.6 run dir has no ceiling
            doc["maxApproaches"] = max_approaches
        (run / "status.json").write_text(json.dumps(doc))


def _hub_approach_cells(registry: Path) -> tuple[dict[str, str], str]:
    """The hub's own approach cells: three terminal runs, real rows, no
    container. Returns the rendered cell per run and the payload key that
    carried them -- both derived, so the prose is checked against the code."""
    from ralphd.cli.ui_server import run_detail, run_list
    _seed_approach_registry(registry)
    rows = {r["runId"]: r for r in run_list(registry)}
    keys = sorted({k for row in rows.values() for k, v in row.items()
                   if "approach" in k.lower() and isinstance(v, str)})
    assert len(keys) == 1, f"expected one rendered approach key, got {keys}"
    key = keys[0]
    cells = {run_id: rows[run_id][key] for run_id, _, _ in APPROACH_FIXTURE}
    # 11.3's summary card renders the SAME string the list cell does.
    detail = run_detail(registry, "aaa-both-known")["status"][key]
    assert detail == cells["aaa-both-known"], (detail, cells)
    return cells, key


@pytest.fixture
def approach_cells(tmp_path):
    return _hub_approach_cells(tmp_path / "registry")


def _server_rendered_paragraph(section: str) -> str:
    for para in re.split(r"\n\s*\n", section):
        if SERVER_RENDERED_MARK in para:
            return _flat(para)
    return ""


def _summary_card_bullet(section: str) -> str:
    for bullet in re.split(r"\n(?=- )", section):
        if "Summary card" in bullet:
            return _flat(bullet)
    return ""


def _approach_cell_problems(cells: dict[str, str], key: str,
                           list_section: str, detail_section: str) -> list[str]:
    problems = []
    para = _server_rendered_paragraph(list_section)
    if not para:
        problems.append("SPEC.md 11.2 no longer says the run-list cells are "
                        f"{SERVER_RENDERED_MARK}")
    elif f"`{key}`" not in para:
        problems.append(f"SPEC.md 11.2 does not name the `{key}` the hub sends")
    else:
        spelled = re.search(rf"`{key}`\s*\(([^)]*)\)", para)
        if not spelled:
            problems.append(f"SPEC.md 11.2 names `{key}` without saying how it "
                            "renders the three cases")
        else:
            said = spelled.group(1)
            for run_id, rendered in sorted(cells.items()):
                if rendered and f"`{rendered}`" not in said:
                    problems.append(
                        f"SPEC.md 11.2 does not show the `{rendered}` the hub "
                        f"renders for a run like {run_id}")
                elif not rendered and not re.search(r"empty|blank", said,
                                                     re.IGNORECASE):
                    problems.append(
                        "SPEC.md 11.2 does not say the cell is empty for a run "
                        f"like {run_id}, which never reached an approach")
    bullet = _summary_card_bullet(detail_section)
    denominator = cells["aaa-both-known"]
    if not bullet:
        problems.append("SPEC.md 11.3 has no summary-card bullet")
    elif f"`{denominator}`" not in bullet:
        problems.append(
            f"SPEC.md 11.3's summary card does not render the approach as "
            f"`{denominator}`, which is what the hub shows")
    return problems


def test_the_hub_approach_cell_is_the_shared_formatters_own_renderings(
        approach_cells):
    cells, key = approach_cells
    # the three cases really are three different answers (task 007's contract)
    assert cells["aaa-both-known"] != cells["bbb-no-ceiling"]
    assert "/" not in cells["bbb-no-ceiling"]
    assert cells["ccc-pre-approach"] == ""
    problems = _approach_cell_problems(cells, key, _spec_section("### 11.2"),
                                       _spec_section("### 11.3"))
    assert not problems, f"SPEC.md section 11: {problems}"


def test_the_approach_cell_check_reads_the_code_not_only_the_prose(
        tmp_path, monkeypatch):
    """Reword the formatter and the unchanged SPEC must start failing -- the
    check cannot be satisfied by prose that merely agrees with itself."""
    from ralphd.cli import ui_server
    monkeypatch.setattr(ui_server, "format_approach",
                        lambda a, m: "" if a in (None, "") else
                        (f"{a} of {m}" if m not in (None, "") else str(a)))
    cells, key = _hub_approach_cells(tmp_path / "registry")
    assert cells["aaa-both-known"] == "2 of 3"
    assert _approach_cell_problems(cells, key, _spec_section("### 11.2"),
                                   _spec_section("### 11.3"))


APPROACH_MUTATIONS = {
    # the exact pre-043d wording of 11.3's summary-card list
    "11.3 bullet loses the denominator":
        ("### 11.3", "approach as `2/3`,", "approach,"),
    "11.3 bullet drops the approach entirely":
        ("### 11.3", "phase, approach as `2/3`, iterations,", "phase, iterations,"),
    # 11.2's server-rendered-cells paragraph, gone as a whole
    "11.2 loses the server-rendered paragraph":
        ("### 11.2", SERVER_RENDERED_MARK, None),
    "11.2 stops naming the payload key":
        ("### 11.2", "`approachDisplay`", "`approachCell`"),
    "11.2 stops spelling the renderings":
        ("### 11.2", ("(`2/3`, bare `2` when the run recorded no ceiling, "
                      "empty when it never reached an approach)"), "(server-side)"),
    "11.2 keeps the denominator but forgets the bare case":
        ("### 11.2", "bare `2` when the run recorded no ceiling, ", ""),
    "11.2 keeps both numbers but forgets the pre-approach case":
        ("### 11.2", ", empty when it never reached an approach", ""),
}


@pytest.mark.parametrize("label", sorted(APPROACH_MUTATIONS))
def test_the_approach_cell_check_would_catch_the_wording_it_replaced(
        label, approach_cells):
    cells, key = approach_cells
    heading, old, new = APPROACH_MUTATIONS[label]
    sections = {h: _spec_section(h) for h in ("### 11.2", "### 11.3")}
    real = sections[heading]
    if new is None:  # drop the whole paragraph holding `old`
        mutated = "\n\n".join(p for p in re.split(r"\n\s*\n", real)
                              if old not in p)
    else:
        assert old in _flat(real), f"SPEC.md {heading} no longer says {old!r}"
        mutated = _flat(real).replace(old, new)
    sections[heading] = mutated
    assert _approach_cell_problems(cells, key, sections["### 11.2"],
                                   sections["### 11.3"]), label


def test_the_hub_delete_route_exists_and_is_described():
    from ralphd.cli import ui_server
    assert hasattr(ui_server, "delete_run") and hasattr(ui_server, "deletion_refusal")
    section = _spec_section("### 11.3")
    assert "`DELETE /api/runs/<id>`" in section
    assert "typed back" in section or "type the run id" in section.lower()


# --------------------------------------------------------------------------
# 12.1 / 13.3: artifact kinds (magic bytes, the allow-list, the SVG
# exclusion, the size cap) and the hub's Content-Security-Policy (task 026,
# issue #54) -- both paired with a code-derived check plus a mutation case.
# --------------------------------------------------------------------------

def _artifact_kind_problems(section: str) -> list[str]:
    from ralphd.engine.state import (
        ARTIFACT_BINARY, ARTIFACT_IMAGE_MIME_TYPES, ARTIFACT_INLINE_MAX_BYTES,
        ARTIFACT_KIND_BINARY, ARTIFACT_KIND_IMAGE, ARTIFACT_KIND_TEXT,
    )
    problems = []
    for name in ("ARTIFACT_KIND_TEXT", "ARTIFACT_KIND_IMAGE", "ARTIFACT_KIND_BINARY",
                 "ARTIFACT_IMAGE_MIME_TYPES", "ARTIFACT_INLINE_MAX_BYTES",
                 "artifact_relpath", "_artifact_kind", "_sniff_image_mime"):
        if name not in section:
            problems.append(f"12.1 does not name {name}")
    for mime in ARTIFACT_IMAGE_MIME_TYPES:
        if mime not in section:
            problems.append(f"12.1 does not name the allow-listed {mime}")
    mib = ARTIFACT_INLINE_MAX_BYTES // (1024 * 1024)
    if f"{mib} MiB" not in section:
        problems.append("12.1 does not state the size cap in MiB")
    if "SVG" not in section:
        problems.append("12.1 does not name the SVG exclusion")
    if "XSS" not in section:
        problems.append("12.1 does not give the reason (XSS) for the SVG exclusion")
    if "nosniff" not in section:
        problems.append("12.1 does not mention X-Content-Type-Options: nosniff")
    if "mimetypes.guess_type" not in section:
        problems.append("12.1 does not rule out mimetypes.guess_type")
    if ARTIFACT_BINARY.split(" -- ")[0].strip("(") not in section:
        problems.append("12.1 does not name the pull wording")
    return problems


def test_the_artifact_kind_section_matches_the_codes_own_vocabulary():
    problems = _artifact_kind_problems(_spec_section("### 12.1"))
    assert not problems, f"SPEC.md 12.1: {problems}"


def test_the_artifact_kind_check_would_catch_a_dropped_claim():
    section = _spec_section("### 12.1")
    for gone in ("ARTIFACT_IMAGE_MIME_TYPES", "SVG", "XSS", "nosniff",
                 "ARTIFACT_INLINE_MAX_BYTES", "mimetypes.guess_type"):
        assert _artifact_kind_problems(_without(section, gone)), gone


def _csp_problems(section: str) -> list[str]:
    from ralphd.cli.ui_server import HUB_CSP
    flat = " ".join(section.splitlines())
    problems = []
    if "HUB_CSP" not in section:
        problems.append("13.3 does not name ui_server.HUB_CSP")
    for directive in HUB_CSP.split("; "):
        if directive not in flat:
            problems.append(f"13.3 does not spell the directive {directive!r}")
    if "unsafe-inline" not in section:
        problems.append("13.3 does not rule out 'unsafe-inline'")
    if "unsafe-eval" not in section:
        problems.append("13.3 does not rule out 'unsafe-eval'")
    if "nosniff" not in section:
        problems.append("13.3 does not connect the CSP to X-Content-Type-Options: nosniff")
    if "_send_json" not in section or "_send_bytes" not in section:
        problems.append("13.3 does not name the two shared response helpers")
    return problems


def test_the_csp_section_matches_the_hub_csp_constant():
    problems = _csp_problems(_spec_section("### 13.3"))
    assert not problems, f"SPEC.md 13.3: {problems}"


def test_the_csp_check_would_catch_a_dropped_directive():
    section = _spec_section("### 13.3")
    for gone in ("HUB_CSP", "frame-ancestors", "unsafe-inline", "unsafe-eval",
                 "_send_bytes"):
        assert _csp_problems(_without(section, gone)), gone


# --------------------------------------------------------------------------
# 15: the deferred list defers nothing the code now does
# --------------------------------------------------------------------------

def _deferred_bullets() -> dict[str, str]:
    """{bolded title: whole bullet text} for section 15."""
    section = _spec_section("## 15. Deferred")
    bullets: dict[str, str] = {}
    current = None
    for line in section.splitlines():
        start = re.match(r"- \*\*(.+?)\*\*", line)
        if start:
            current = start.group(1)
            bullets[current] = line
        elif current and line.startswith("  "):
            bullets[current] += "\n" + line
        elif not line.strip():
            current = None
    return bullets


def test_the_deferred_list_is_parseable_and_substantive():
    bullets = _deferred_bullets()
    assert len(bullets) >= 6, sorted(bullets)


def test_the_deferred_auto_resume_default_matches_the_literal():
    """The one flip the entry promises is a single literal; when it flips, this
    entry has to go, and this test is what says so."""
    from ralphd.cli.main import AUTO_RESUME_DEFAULT
    entry = [t for t in _deferred_bullets() if "auto_resume" in t]
    if AUTO_RESUME_DEFAULT:
        assert not entry, ("`auto_resume` now defaults ON, so SPEC.md 15 must "
                           "stop deferring it")
    else:
        assert entry, "SPEC.md 15 no longer explains the opt-in default"


OLD_IMAGE_ENTRY = (
    "- **A published Docker image and `pipx` packaging.** The image builds and "
    "runs\n  locally — the `-m docker` tier proves it — and the wheel builds, but "
    "there is\n  no publishing pipeline to push either to a registry or to PyPI, "
    "so `--image`\n  points at a locally built tag and installation is "
    "`pip install -e .`.")


def _delivered_capabilities() -> list[tuple[bool, str]]:
    """(the code fact, the phrase a deferred *title* may therefore not claim).

    A title is the claim a reader skims; the body may still mention `pipx` as an
    install shape, which is why only titles are checked here.
    """
    from ralphd.cli import image, ui_server
    from ralphd.engine import pricing_aws
    from ralphd.engine.config import PRICE_STRATEGIES
    return [
        (bool(image.PACKAGED_FILES), "pipx packaging"),
        (bool(image.IMAGE_INPUTS), "content-hashed image"),
        ("aws" in PRICE_STRATEGIES and bool(pricing_aws.RATES), "rate table"),
        (hasattr(ui_server, "delete_run"), "one-command delete"),
        (hasattr(ui_server, "iteration_view"), "run self-explanation"),
    ]


def _deferred_problems(titles: list[str]) -> list[str]:
    problems = []
    for holds, phrase in _delivered_capabilities():
        assert holds, phrase  # the probe itself must be true of the code
        for title in titles:
            plain = title.replace("`", "").lower()
            if phrase in plain:
                problems.append(f"deferred entry {title!r} defers {phrase!r}, "
                                f"which v0.6 ships")
    return problems


def test_nothing_deferred_is_something_the_code_now_does():
    problems = _deferred_problems(list(_deferred_bullets()))
    assert not problems, f"SPEC.md 15: {problems}"


def test_the_deferred_check_would_catch_the_old_image_entry():
    title = re.match(r"- \*\*(.+?)\*\*", OLD_IMAGE_ENTRY).group(1)
    problems = _deferred_problems([title])
    assert problems and "pipx packaging" in problems[0], problems


def test_the_image_entry_defers_publishing_and_not_the_build():
    from ralphd.cli import image
    entry = [b for t, b in _deferred_bullets().items() if "image" in t.lower()]
    assert len(entry) == 1, [t for t in _deferred_bullets()]
    body = entry[0]
    assert "publish" in body.lower(), body
    assert bool(image.PACKAGED_FILES)
    # the old wording paired the unbuilt publishing pipeline with `pipx`
    # packaging, which this wave decided and implemented (task 038, #20 H4).
    assert "packaging" not in body.split("What is deferred")[0]
    assert "packaging" in OLD_IMAGE_ENTRY.split("What is deferred")[0]
