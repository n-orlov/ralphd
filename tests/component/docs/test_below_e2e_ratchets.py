"""The fake-clock and nested-pytest ratchets (PRD A.5): below e2e, a test module sleeps on the
real clock, reads it, or starts a nested pytest only if the checked-in, shrink-only allowlist
of that ratchet names it (tests/data/ratchets/{fake-clock,nested-pytest}-allowlist.txt).

The real tree is held to both, each allowlist is held to its frozen launch seed, the scan is
shown to cover tests/unit/ and tests/component/ and leave tests/e2e/ out, and both ratchets are proven on
planted trees: a new offender module, a stale entry (module deleted, moved to tests/e2e/ or
cleaned), an entry that was never a launch module, and a `git mv` of an allowlisted offender
into tests/component/<area>/ carried by the rename map against a new module with the same
offence. The planted sources are strings, so this module itself offends in neither way.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from tests import below_e2e_ratchets as ratchets
from tests import tier_layers

REPO = Path(__file__).resolve().parents[3]

# The frozen seeds: the modules each ratchet flags at the launch tree.
LAUNCH = {
    "fake-clock": (106, "4c6504fdd26b19d12431c58d3466dc7131d52420b3d2335ee0bfec6146b65d23"),
    "nested-pytest": (13, "6901abfbe29d1458872bd3c15a85979e0b178846a0ba2036963f9ca234267d98"),
}

OFFENCE = {
    "fake-clock": "import time\n\n\ndef test_x():\n    time.sleep(1)\n",
    "nested-pytest": (
        "import subprocess\nimport sys\n\n\ndef test_x():\n"
        "    subprocess.run([sys.executable, '-m', 'pytest', '-q'])\n"),
}
CLEAN = "def test_x():\n    assert True\n"
BY_NAME = {r.name: r for r in ratchets.RATCHETS}
NAMES = sorted(BY_NAME)


def _tree(root: Path, modules: dict[str, str], allowed: list[str], ratchet: str, *,
          launch: list[str] | None = None,
          rename_map: dict[str, str] | None = None) -> Path:
    """A planted tree: its test modules, one ratchet's
    allowlist and launch seed (default: the allowlist as planted) and a rename map."""
    spec = BY_NAME[ratchet]
    files = dict(modules)
    files[f"{tier_layers.DATA_DIR}/{tier_layers.RENAME_MAP_FILE}"] = json.dumps(rename_map or {})
    files[f"{ratchets.DATA_DIR}/{spec.allowlist_file}"] = "".join(f"{m}\n" for m in allowed)
    files[f"{ratchets.DATA_DIR}/{spec.launch_file}"] = "".join(f"{m}\n" for m in (allowed if launch is None else launch))
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def _problems(root: Path, ratchet: str) -> list[str]:
    return ratchets.ratchet_problems(root, BY_NAME[ratchet])


# --- the real tree ---------------------------------------------------------

@pytest.mark.parametrize("ratchet", NAMES)
def test_the_repository_obeys_the_ratchet(ratchet):
    assert _problems(REPO, ratchet) == []


@pytest.mark.parametrize("ratchet", NAMES)
def test_the_launch_seed_is_frozen(ratchet):
    spec = BY_NAME[ratchet]
    size, digest = LAUNCH[ratchet]
    assert len(ratchets.launch_modules(REPO, spec)) == size
    assert hashlib.sha256((REPO / ratchets.DATA_DIR / spec.launch_file).read_bytes()).hexdigest() == digest


@pytest.mark.parametrize("ratchet", NAMES)
def test_the_allowlist_is_a_subset_of_the_seed_through_the_rename_map(ratchet):
    spec = BY_NAME[ratchet]
    rename_map = tier_layers.load_rename_map(REPO)
    seed = ratchets.launch_modules(REPO, spec)
    images = set(seed) | {tier_layers.map_id(m, rename_map) for m in seed}
    entries = ratchets.allowlist(REPO, spec)
    assert [e for e in entries if e not in images] == []
    assert len(entries) <= len(seed)


def test_the_scan_covers_the_layers_below_e2e_and_leaves_e2e_out():
    """The modules holding a `docker` or `browser` reference node are tests/e2e/ modules now
    (or have been split so their other nodes sit below), and a module under tests/e2e/ is
    outside the scan together with its entry."""
    rename_map = tier_layers.load_rename_map(REPO)
    reference = {
        tier_layers.map_id(node, rename_map).split("::", 1)[0]
        for marker in ("docker", "browser")
        for node in tier_layers.reference_ids(REPO)[marker]}
    assert len(reference) == 35
    assert {tier_layers.layer_of(m) for m in reference} == {"e2e"}
    scanned = set(ratchets.scanned_modules(REPO))
    assert not {m for m in scanned if tier_layers.layer_of(m) == "e2e"}
    assert scanned == {m for m in tier_layers.list_test_modules(REPO)
                       if tier_layers.layer_of(m) in ("unit", "component")}
    assert reference <= set(tier_layers.list_test_modules(REPO))


# --- what counts ------------------------------------------------------------

@pytest.mark.parametrize("source, what", [
    ("import time\ntime.sleep(2)\n", "time.sleep"),
    ("from time import sleep\nsleep(0.1)\n", "time.sleep"),
    ("import time as t\nt.sleep(1)\n", "time.sleep"),
    ("import asyncio\n\nasync def f():\n    await asyncio.sleep(0.5)\n", "asyncio.sleep with a non-zero literal"),
    ("from asyncio import sleep as nap\n\nasync def f():\n    await nap(3)\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f():\n    await asyncio.sleep(delay=0.5)\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f():\n    await asyncio.sleep(result='x', delay=2)\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f():\n    await asyncio.sleep(1, result='x')\n", "asyncio.sleep with a non-zero literal"),
    ("from asyncio import sleep as nap\n\nasync def f():\n    await nap(delay=-0.25)\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio as aio\n\nasync def f():\n    await aio.sleep(delay=+3)\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(*(), delay=0.125)\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(*args, delay=1)\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**kw, delay=0.5)\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(*[0.5])\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(*(), *(2,), result=None)\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(*args, 0.5)\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(*{0.25})\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**{'delay': 0.5})\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**{**{'delay': 1}})\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**dict(delay=2))\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(0.1 * 3)\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(delay=1 / 4)\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\nimport functools\n\nasync def f():\n    await functools.partial(asyncio.sleep, 0.5)()\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\nfrom functools import partial\n\nasync def f():\n    await partial(asyncio.sleep, delay=1)()\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**dict({'delay': 0.375}))\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**dict([('delay', 0.5)]))\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**dict({'delay': 0}, delay=0.5))\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**dict(kw, delay=1))\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**{'delay': 0, 'delay': 2})\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**{'delay': 0.5, **kw})\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**dict.fromkeys(['delay'], 0.25))\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**({'delay': 0} | {'delay': 1}))\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**{'del' + 'ay': 0.5})\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(0.5 if args else 0)\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(args or 0.5)\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(float('0.5'))\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep((0, 0.5)[1])\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**{'delay': 0.5 if args else 0})\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**({'delay': 0.5} if args else {}))\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(True)\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\nfrom functools import partial\n\nasync def f():\n    await partial(asyncio.sleep, delay=0)(delay=0.5)\n", "asyncio.sleep with a non-zero literal"),
    ("import time\nstart = time.time()\n", "time.time"),
    ("import time\nstart = time.monotonic()\n", "time.monotonic"),
    ("import time\nclock = time.monotonic\n", "time.monotonic"),
    ("from time import monotonic\nmonotonic()\n", "time.monotonic"),
    ("import datetime\ndatetime.datetime.now()\n", "datetime.now"),
    ("from datetime import datetime\ndatetime.now()\n", "datetime.now"),
    ("from datetime import datetime as dt\ndt.utcnow()\n", "datetime.utcnow"),
])
def test_the_fake_clock_scan_finds(source, what):
    assert what in {w for _, w in ratchets.fake_clock_offences(source)}


@pytest.mark.parametrize("source", [
    "import asyncio\n\nasync def f():\n    await asyncio.sleep(0)\n",
    "import asyncio\n\nasync def f(d):\n    await asyncio.sleep(d)\n",
    "import asyncio\n\nasync def f():\n    await asyncio.sleep(delay=0)\n",
    "import asyncio\n\nasync def f(d):\n    await asyncio.sleep(delay=d)\n",
    "import asyncio\n\nasync def f():\n    await asyncio.sleep(0, result=5)\n",
    "import asyncio\n\nasync def f():\n    await asyncio.sleep(result=5)\n",
    "import asyncio\n\nasync def f(**kw):\n    await asyncio.sleep(**kw)\n",
    "import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(*(), delay=0)\n",
    "import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(*[0])\n",
    "import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(*args)\n",
    "import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(*args, result=1)\n",
    "import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(*args, delay=kw)\n",
    "import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**{'result': 3})\n",
    "import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**{'delay': 0}, result=2)\n",
    "import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**dict(delay=0.0))\n",
    "import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(1 - 1)\n",
    "import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(delay=0.0)\n",
    "import asyncio\nfrom functools import partial\n\nasync def f():\n    await partial(asyncio.sleep, 0)()\n",
    "import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**{'delay': 0.375, **{'delay': 0}, 'result': 42})\n",
    "import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**dict([('delay', 0.5)], delay=0))\n",
    "import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**{'delay': 2, 'delay': 0})\n",
    "import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**{'delay': 0.5, **{'delay': 0, **kw}})\n",
    "import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**dict.fromkeys(['delay'], 0))\n",
    "import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**({'delay': 1} | {'delay': 0}))\n",
    "import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(0 if args else 0.0)\n",
    "import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(0.5 and 0)\n",
    "import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep((0, 0.5)[0])\n",
    "import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**({'delay': 0} if args else {'delay': 0.0}))\n",
    "import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**dict(kw))\n",
    "import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**dict({'delay': 1}, **{'delay': 0}))\n",
    "import asyncio\nfrom functools import partial\n\nasync def f():\n    await partial(asyncio.sleep, delay=0.5)(delay=0)\n",
    "import time\n\ndef f(fake):\n    time.monotonic = fake\n",
    "import time\n\ndef f():\n    '''time.sleep(1) in prose'''\n    return 'time.time()'\n",
    "import datetime\n\ndef f():\n    return datetime.datetime(2026, 1, 1)\n",
    "import time\n\ndef f():\n    return time.perf_counter()\n",
    "def f(time):\n    return time.sleep\n",
])
def test_the_fake_clock_scan_leaves_alone(source):
    assert ratchets.fake_clock_offences(source) == []


@pytest.mark.parametrize("source, what", [
    ("import pytest\n\ndef test_x():\n    pytest.main(['-q'])\n", "pytest.main"),
    ("from pytest import main\n\ndef test_x():\n    main()\n", "pytest.main"),
    ("import subprocess, sys\nsubprocess.run([sys.executable, '-m', 'pytest'])\n",
     "run running pytest in a subprocess"),
    ("import subprocess\nsubprocess.check_output(['pytest', '-q'])\n",
     "check_output running pytest in a subprocess"),
    ("import os\nos.system('python -m pytest tests/')\n", "system running pytest in a subprocess"),
    ("import subprocess\nsubprocess.Popen('pytest -q', shell=True)\n", "Popen running pytest in a subprocess"),
    ("import sys\nCMD = [sys.executable, '-m', 'pytest', '-q']\n", "a `-m pytest` command line"),
    ("def test_x(pytester):\n    pytester.runpytest_subprocess()\n", "pytester.runpytest_subprocess"),
])
def test_the_nested_pytest_scan_finds(source, what):
    assert what in {w for _, w in ratchets.nested_pytest_offences(source)}


@pytest.mark.parametrize("source", [
    "def test_x(pytester):\n    pytester.runpytest_inprocess()\n",
    "import subprocess\nsubprocess.run(['git', 'status'])\n",
    "import pytest\n\n@pytest.mark.parametrize('a', [1])\ndef test_x(a):\n    pass\n",
    "NAME = 'pytest'\n",
    "import subprocess\nsubprocess.run(['python', '-c', 'print(1)'])\n",
])
def test_the_nested_pytest_scan_leaves_alone(source):
    assert ratchets.nested_pytest_offences(source) == []


# --- planted trees -----------------------------------------------------------

@pytest.mark.parametrize("ratchet", NAMES)
def test_an_allowed_offender_passes(tmp_path, ratchet):
    _tree(tmp_path, {"tests/component/engine/test_old.py": OFFENCE[ratchet]}, ["tests/component/engine/test_old.py"], ratchet)
    assert _problems(tmp_path, ratchet) == []


@pytest.mark.parametrize("where", [
    "tests/unit/test_new.py", "tests/component/engine/test_new.py", "tests/component/hub/test_new.py"])
@pytest.mark.parametrize("ratchet", NAMES)
def test_a_new_offender_module_fails_and_is_named(tmp_path, ratchet, where):
    _tree(tmp_path, {"tests/component/engine/test_old.py": OFFENCE[ratchet], where: OFFENCE[ratchet]},
          ["tests/component/engine/test_old.py"], ratchet)
    problems = _problems(tmp_path, ratchet)
    assert len(problems) == 1, problems
    assert problems[0].startswith(f"{where}:")
    assert f"not on the {ratchet} allowlist" in problems[0]


SLEEP = "import asyncio\n\n\nasync def test_x(args, kw):\n    await asyncio.sleep({})\n"


@pytest.mark.parametrize("call", [
    "0.125", "1, result=None", "*[0.5]", "*args, 0.5",
    "delay=0.125", "result=None, delay=2", "*(), delay=0.125", "*args, delay=1", "**kw, delay=0.5",
    "**{'delay': 0.5}", "**dict(delay=3)", "**dict({'delay': 0.375})", "**dict([('delay', 0.5)])",
    "**{'delay': 0, 'delay': 2}", "**{'delay': 0.5, **kw}", "**({'delay': 0} | {'delay': 1})",
])
@pytest.mark.parametrize("where", ["tests/unit/test_nap.py", "tests/component/engine/test_nap.py"])
def test_a_planted_nonzero_sleep_fails_whether_the_delay_is_positional_or_keyword(tmp_path, where, call):
    _tree(tmp_path, {where: SLEEP.format(call)}, [], "fake-clock")
    problems = _problems(tmp_path, "fake-clock")
    assert len(problems) == 1, problems
    assert problems[0].startswith(f"{where}:5: asyncio.sleep with a non-zero literal")


@pytest.mark.parametrize("call", [
    "0", "0.0, result=None", "*[0]", "*args", "delay=0", "*(), delay=0", "**{'delay': 0}", "delay=0.0, result=1",
    "**{'delay': 0.375, **{'delay': 0}, 'result': 42}", "**dict([('delay', 0.5)], delay=0)",
    "**{'delay': 2, 'delay': 0}", "**({'delay': 1} | {'delay': 0})",
])
def test_a_planted_zero_delay_yield_passes_whether_positional_or_keyword(tmp_path, call):
    _tree(tmp_path, {"tests/component/engine/test_yield.py": SLEEP.format(call)}, [], "fake-clock")
    assert _problems(tmp_path, "fake-clock") == []


@pytest.mark.parametrize("ratchet", NAMES)
def test_a_new_offence_in_a_clean_module_that_is_not_listed_fails(tmp_path, ratchet):
    _tree(tmp_path, {"tests/component/hub/test_clean.py": OFFENCE[ratchet]}, [], ratchet)
    assert len(_problems(tmp_path, ratchet)) == 1


@pytest.mark.parametrize("ratchet", NAMES)
def test_an_e2e_module_is_not_scanned(tmp_path, ratchet):
    _tree(tmp_path, {"tests/e2e/test_real.py": OFFENCE[ratchet]}, [], ratchet)
    assert _problems(tmp_path, ratchet) == []


@pytest.mark.parametrize("ratchet", NAMES)
def test_a_stale_entry_whose_module_was_deleted_fails(tmp_path, ratchet):
    _tree(tmp_path, {"tests/component/engine/test_other.py": CLEAN}, ["tests/component/engine/test_gone.py"], ratchet)
    problems = _problems(tmp_path, ratchet)
    assert len(problems) == 1 and problems[0].startswith("tests/component/engine/test_gone.py:")
    assert "left the scan" in problems[0]


@pytest.mark.parametrize("ratchet", NAMES)
def test_a_stale_entry_whose_module_moved_to_e2e_fails(tmp_path, ratchet):
    _tree(tmp_path, {"tests/e2e/test_old.py": OFFENCE[ratchet]}, ["tests/component/engine/test_old.py"], ratchet,
          rename_map={"tests/component/engine/test_old.py": "tests/e2e/test_old.py"})
    problems = _problems(tmp_path, ratchet)
    assert len(problems) == 1, problems
    assert "left the scan" in problems[0] and "moved to tests/e2e/" in problems[0]


@pytest.mark.parametrize("ratchet", NAMES)
def test_a_stale_entry_whose_module_no_longer_offends_fails(tmp_path, ratchet):
    _tree(tmp_path, {"tests/component/engine/test_old.py": CLEAN}, ["tests/component/engine/test_old.py"], ratchet)
    problems = _problems(tmp_path, ratchet)
    assert len(problems) == 1 and "no longer offends" in problems[0]


@pytest.mark.parametrize("ratchet", NAMES)
def test_an_entry_that_was_never_a_launch_module_fails(tmp_path, ratchet):
    _tree(tmp_path, {"tests/component/engine/test_new.py": OFFENCE[ratchet]}, ["tests/component/engine/test_new.py"], ratchet,
          launch=["tests/component/engine/test_other.py"])
    problems = _problems(tmp_path, ratchet)
    assert len(problems) == 1 and "not a launch module" in problems[0]


@pytest.mark.parametrize("ratchet", NAMES)
def test_a_git_mv_of_an_allowlisted_offender_into_a_component_area_passes_through_the_rename_map(
        tmp_path, ratchet):
    """The entry is keyed by the launch path: the module moves with `git mv`, the rename map
    carries the entry, and a new module with the same offence is still refused."""
    old, new = "tests/unit/test_old.py", "tests/component/engine/test_old.py"
    _tree(tmp_path, {old: OFFENCE[ratchet]}, [old], ratchet)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run([*git, "add", "-A"], cwd=tmp_path, check=True)
    (tmp_path / new).parent.mkdir(parents=True)
    subprocess.run([*git, "mv", old, new], cwd=tmp_path, check=True)

    # The module moved and nothing else was edited: the allowlist still
    # names the launch path. Unmapped, the move reads as a stale entry plus a new offender.
    unmapped = _problems(tmp_path, ratchet)
    assert len(unmapped) == 2, unmapped

    (tmp_path / tier_layers.DATA_DIR / tier_layers.RENAME_MAP_FILE).write_text(json.dumps({old: new}))
    assert _problems(tmp_path, ratchet) == []

    (tmp_path / "tests/component/engine/test_new.py").write_text(OFFENCE[ratchet])
    problems = _problems(tmp_path, ratchet)
    assert len(problems) == 1 and problems[0].startswith("tests/component/engine/test_new.py:")


# A literal `False` or `True` indexes a display as the int it is (`False` is 0, `True` is 1),
# so the scan must pick the same element as Python for a tuple and a list, and for a delay
# given positionally or by keyword. Plus indexes the finding did not list: a negated bool,
# a bool inside arithmetic, and a bool against a three-element display.
_SELECTION = [
    # (display, index, element Python selects)
    ("(0, 0.5)", "True", 0.5), ("(0.5, 0)", "True", 0), ("(0, 0.5)", "False", 0), ("(0.5, 0)", "False", 0.5),
    ("[0, 0.5]", "True", 0.5), ("[0.5, 0]", "True", 0), ("[0, 0.5]", "False", 0), ("[0.5, 0]", "False", 0.5),
    ("(0.5, 0, 0.5)", "-True", 0.5), ("(0, 0.5, 0)", "-True", 0), ("[0.5, 0, 0.5]", "True + 0", 0),
    ("[0, 0.5, 0]", "True + True", 0), ("(0, 0.5)", "-True", 0.5), ("[0.5, 0]", "-False", 0.5),
    # A `*` over a literal display is unpacked in place before the index applies: the finding's
    # own two, each with its other index (a selected zero beside an unpacked non-zero).
    ("(0, *(0.625,))", "True", 0.625), ("(0, *(0.625,))", "False", 0),
    ("[*(0.25,), 0]", "False", 0.25), ("[*(0.25,), 0]", "True", 0),
    # The same rule, cases the finding did not list: a list unpacked into a tuple, a tuple
    # unpacked into a list, two and nested unpackings, an empty one, a one-element set, a
    # bytes constant (its items are ints), and a `*` over a name with the index before it or
    # counted from the end after it.
    ("(*[0.5], 0)", "True", 0), ("(*[0.5], 0)", "False", 0.5),
    ("[0, *(0.5, 0)]", "True", 0.5), ("[0, *(0, 0.5)]", "True", 0),
    ("(*(0,), *(0.5,))", "True", 0.5), ("[*[0.5], *[0]]", "True", 0),
    ("(0, *(*(0.5,),))", "True", 0.5), ("[*(), 0.5, 0]", "False", 0.5), ("(*(), 0, 0.5)", "False", 0),
    ("(0, *{0.5})", "True", 0.5), ("[0, *{0.5}]", "False", 0),
    ('(0, *b"\\x01")', "True", 1), ('[*b"\\x01", 0]', "True", 0),
    ("(0.5, *rest)", "False", 0.5), ("[0, *rest]", "False", 0),
    ("(*rest, 0.5)", "-True", 0.5), ("[*rest, 0]", "-True", 0),
]
_DELAY = {
    "positional": "await asyncio.sleep({})",
    "keyword": "await asyncio.sleep(delay={})",
    "star-mapping": "await asyncio.sleep(**{{'delay': {}}})",
}


def _selection_cases():
    for display, index, chosen in _SELECTION:
        for how, call in _DELAY.items():
            source = ("import asyncio\n\nasync def f():\n    "
                      + call.format(f"{display}[{index}]") + "\n")
            yield pytest.param(display, index, chosen, source, id=f"{display}[{index}]-{how}")


@pytest.mark.parametrize("display, index, chosen, source", list(_selection_cases()))
def test_a_bool_index_into_a_display_selects_the_element_python_selects(display, index, chosen, source):
    # The table states what Python does (`rest` stands for a `*` the scan cannot see into).
    assert eval(f"{display}[{index}]", {"rest": (0, 0)}) == chosen
    offences = [w for _, w in ratchets.fake_clock_offences(source)]
    assert offences == (["asyncio.sleep with a non-zero literal"] if chosen else [])
