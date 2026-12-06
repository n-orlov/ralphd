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

import ast
import hashlib
import json
import subprocess
import sys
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

# A scan of every module below e2e: 80 s measured on a contended agent (proof build 19), too close
# to the global 120 s per-test timeout, so it states its own bound.
@pytest.mark.timeout(360)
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
    # 37: the hub's browser tests are three modules since the extended shard split
    assert len(reference) == 37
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
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(*(), delay=0.125)\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(*args, delay=1)\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**kw, delay=0.5)\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(*[0.5])\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(*(), *(2,), result=None)\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(*args, 0.5)\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(*{0.25})\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**{'delay': 0.5})\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**{**{'delay': 1}})\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**dict(delay=2))\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(0.1 * 3)\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(delay=1 / 4)\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\nimport functools\n\nasync def f():\n    await functools.partial(asyncio.sleep, 0.5)()\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\nfrom functools import partial\n\nasync def f():\n    await partial(asyncio.sleep, delay=1)()\n", "asyncio.sleep with a non-zero literal"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**dict({'delay': 0.375}))\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**dict([('delay', 0.5)]))\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**dict({'delay': 0}, delay=0.5))\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**dict(kw, delay=1))\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**{'delay': 0, 'delay': 2})\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**{'delay': 0.5, **kw})\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**dict.fromkeys(['delay'], 0.25))\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**({'delay': 0} | {'delay': 1}))\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**{'del' + 'ay': 0.5})\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(0.5 if args else 0)\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(args or 0.5)\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(float('0.5'))\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep((0, 0.5)[1])\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**{'delay': 0.5 if args else 0})\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(**({'delay': 0.5} if args else {}))\n", "asyncio.sleep with a delay the scan cannot prove zero"),
    ("import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(True)\n", "asyncio.sleep with a delay the scan cannot prove zero"),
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
    "import asyncio\n\nasync def f():\n    await asyncio.sleep(delay=0)\n",
    "import asyncio\n\nasync def f():\n    await asyncio.sleep(0, result=5)\n",
    "import asyncio\n\nasync def f():\n    await asyncio.sleep(result=5)\n",
    "import asyncio\n\nasync def f(args, kw):\n    await asyncio.sleep(delay=0.0)\n",
    "import asyncio\nfrom functools import partial\n\nasync def f():\n    await partial(asyncio.sleep, 0)()\n",
    "import time\n\ndef f(fake):\n    time.monotonic = fake\n",
    "import time\n\ndef f():\n    '''time.sleep(1) in prose'''\n    return 'time.time()'\n",
    "import datetime\n\ndef f():\n    return datetime.datetime(2026, 1, 1)\n",
    "import time\n\ndef f():\n    return time.perf_counter()\n",
    "def f(time):\n    return time.sleep\n",
])
def test_the_fake_clock_scan_leaves_alone(source):
    assert ratchets.fake_clock_offences(source) == []


@pytest.mark.parametrize("source", [
    "import asyncio\n\nasync def f(d):\n    await asyncio.sleep(d)\n",
    "import asyncio\n\nasync def f(d):\n    await asyncio.sleep(delay=d)\n",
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
])
def test_the_fake_clock_scan_flags_a_delay_it_cannot_prove_zero(source):
    # Once spelled out as legal (a function parameter, unpacking, arithmetic over zeros, a display
    # index, a nonzero keyword the call replaces): none of these is form A, B or C zero, so each is flagged.
    assert {w for _, w in ratchets.fake_clock_offences(source)} <= {"asyncio.sleep with a delay the scan cannot prove zero", "asyncio.sleep with a non-zero literal"}
    assert ratchets.fake_clock_offences(source)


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
    "0.125", "1, result=None", "delay=0.125", "result=None, delay=2", "-0.25", "delay=+3",
    "0.5, result='x'", "1e-3", "ONE", "delay=ONE",
])
@pytest.mark.parametrize("where", ["tests/unit/test_nap.py", "tests/component/engine/test_nap.py"])
def test_a_planted_nonzero_sleep_fails_whether_the_delay_is_positional_or_keyword(tmp_path, where, call):
    source = "ONE = 1\n" + SLEEP.format(call)
    _tree(tmp_path, {where: source}, [], "fake-clock")
    problems = _problems(tmp_path, "fake-clock")
    assert len(problems) == 1, problems
    assert problems[0].startswith(f"{where}:6: asyncio.sleep with a non-zero literal")


@pytest.mark.parametrize("call", [
    "0", "0.0, result=None", "delay=0", "delay=0.0, result=1", "-0.0", "+0", "delay=-0", "",
    "result=5", "ZERO", "delay=ZERO", "ZERO, result=1", "0, result=ZERO",
])
def test_a_planted_zero_delay_yield_passes_whether_positional_or_keyword(tmp_path, call):
    source = "ZERO = 0\n" + SLEEP.format(call)
    _tree(tmp_path, {"tests/component/engine/test_yield.py": source}, [], "fake-clock")
    assert _problems(tmp_path, "fake-clock") == []


def _sleeping(body: str, header: str = "async def f(a, kw):") -> str:
    return "import asyncio\n\n\n" + header + "\n" + "".join(
        f"    {line}\n" for line in body.strip("\n").split("\n"))


@pytest.mark.parametrize("delay", ["0", "delay=0", "0.0", "-0", "ZERO", "delay=ZERO", "ALIAS"])
@pytest.mark.parametrize("how, source", [
    ("module name, form B", "ZERO = 0\nALIAS = 0.0\nasync def f():\n    await asyncio.sleep({})\n"),
    ("local name bound to a literal, form C",
     "async def f():\n    d = 0\n    await asyncio.sleep({})\n"),
    ("local name bound to a module name, form C",
     "ZERO = 0\nALIAS = 0.0\nasync def f():\n    d = ZERO\n    await asyncio.sleep({})\n"),
    ("module name at module level", "ZERO = 0\nALIAS = 0.0\nasyncio.sleep({})\n"),
    ("an annotated assignment", "ZERO: int = 0\nALIAS: float = 0.0\nasyncio.sleep({})\n"),
])
def test_forms_b_and_c_pass_when_the_name_is_zero(how, source, delay):
    if "d = " in source and delay in ("ZERO", "delay=ZERO", "ALIAS"):
        delay = delay.replace("ZERO", "d").replace("ALIAS", "d")
    assert ratchets.fake_clock_offences(source.format(delay)) == [], how


@pytest.mark.parametrize("source, what", [
    # a form B or C name bound to a nonzero literal is provably nonzero
    ("ONE = 1\nasync def f():\n    await asyncio.sleep(ONE)\n", "non-zero literal"),
    ("async def f():\n    d = 0.5\n    await asyncio.sleep(delay=d)\n", "non-zero literal"),
    ("ONE = 1\nasync def f():\n    d = ONE\n    await asyncio.sleep(d)\n", "non-zero literal"),
    # a name outside forms B and C is not provable
    ("async def f(a):\n    await asyncio.sleep(a)\n", "cannot prove"),
    ("D = 0\nD = 0\nasync def f():\n    await asyncio.sleep(D)\n", "cannot prove"),
    ("D = 0\nD += 1\nasync def f():\n    await asyncio.sleep(D)\n", "cannot prove"),
    ("D = 0\nasync def f():\n    global D\n    D = 1\n    await asyncio.sleep(D)\n", "cannot prove"),
    # D is not form B (g binds it too), so a form C chain through it is not provable either
    ("D = 0\nasync def g(D):\n    pass\nasync def f():\n    d = D\n    await asyncio.sleep(d)\n",
     "cannot prove"),
    # a class body's namespace comes from the metaclass, so no read there is provable
    ("class C:\n    d = 0\n    x = asyncio.sleep(d)\n", "cannot prove"),
    ("ZERO = 0\nclass C:\n    x = asyncio.sleep(ZERO)\n", "cannot prove"),
    ("async def f():\n    d = 0\n    class C:\n        x = asyncio.sleep(delay=d)\n", "cannot prove"),
    # a type parameter shadows the module name it repeats
    *([("ZERO = 0\nasync def f[ZERO]():\n    await asyncio.sleep(ZERO)\n", "cannot prove")]
      if sys.version_info >= (3, 12) else []),
    ("D = 0\nimport D\nasync def f():\n    await asyncio.sleep(D)\n", "cannot prove"),
    ("D = 0\nfrom os import *\nasync def f():\n    await asyncio.sleep(D)\n", "cannot prove"),
    ("D = 0\nfor D in (1,):\n    pass\nasync def f():\n    await asyncio.sleep(D)\n", "cannot prove"),
    ("D = 0\nasync def f():\n    await asyncio.sleep(D := 1)\n", "cannot prove"),
    ("async def f():\n    d = 0\n    d = 1\n    await asyncio.sleep(d)\n", "cannot prove"),
    ("async def f():\n    d = 0\n    d += 1\n    await asyncio.sleep(d)\n", "cannot prove"),
    ("async def f():\n    d = 0\n    del d\n    await asyncio.sleep(d)\n", "cannot prove"),
    ("async def f():\n    d = e = 1\n    await asyncio.sleep(d)\n", "non-zero literal"),
    ("async def f():\n    d = (a, b) = (0, 0)\n    await asyncio.sleep(d)\n", "cannot prove"),
    ("async def f():\n    d, e = 0, 0\n    await asyncio.sleep(d)\n", "cannot prove"),
    ("async def f():\n    d = len('x')\n    await asyncio.sleep(d)\n", "cannot prove"),
    ("async def f(x):\n    d = x\n    await asyncio.sleep(d)\n", "cannot prove"),
    ("async def f():\n    d = 0\n    async def g():\n        nonlocal d\n        d = 1\n"
     "    await asyncio.sleep(d)\n", "cannot prove"),
    ("async def f():\n    with open('x') as d:\n        pass\n    await asyncio.sleep(d)\n", "cannot prove"),
    ("async def f():\n    try:\n        pass\n    except OSError as d:\n        await asyncio.sleep(d)\n",
     "cannot prove"),
    ("async def f():\n    d = 0\n    await asyncio.sleep(lambda d: d)\n", "cannot prove"),
    ("async def f():\n    d = 0\n    return [await asyncio.sleep(d) for d in (1,)]\n", "cannot prove"),
    ("class C:\n    D = 0\n    async def f(self):\n        await asyncio.sleep(D)\n", "cannot prove"),
    ("async def f():\n    d = a_name_never_bound\n    await asyncio.sleep(d)\n", "cannot prove"),
    # inside a class Python mangles `__d` to `_C__d`: a read there is not provable, and a
    # binding there counts under both spellings
    ("__d = 0\n_C__d = 1\nclass C:\n    async def f(self):\n        await asyncio.sleep(__d)\n",
     "cannot prove"),
    ("_C__d = 0\nclass C:\n    async def f(self):\n        d = __d\n        await asyncio.sleep(d)\n",
     "cannot prove"),
    ("_C__d = 0\nclass C:\n    def m(self):\n        global __d\n        __d = 1\n"
     "async def f():\n    await asyncio.sleep(_C__d)\n", "cannot prove"),
    ("async def f():\n    await asyncio.sleep(never_bound)\n", "cannot prove"),
])
def test_a_name_is_legal_only_as_form_b_or_c(source, what):
    labels = [w for _, w in ratchets.fake_clock_offences("import asyncio\n" + source)]
    assert labels and all(what in w for w in labels), labels


# --- a name is looked up in the scope Python evaluates it in -----------------

@pytest.mark.parametrize("delay", ["d", "delay=d"])
@pytest.mark.parametrize("how, source", [
    ("one chained assignment in a function", "async def f():\n    d = other = 0\n    await asyncio.sleep({})\n"),
    ("one chained assignment to a form B name",
     "ZERO = 0\nasync def f():\n    other = d = ZERO\n    await asyncio.sleep({})\n"),
    ("one chained assignment naming the name twice",
     "async def f():\n    d = d = 0.0\n    await asyncio.sleep({})\n"),
    ("a chained module-level form B name", "d = OTHER = 0\nasync def f():\n    await asyncio.sleep({})\n"),
])
def test_a_chained_assignment_is_one_binding_of_each_target(tmp_path, how, source, delay):
    source = "import asyncio\n" + source.format(delay)
    assert ratchets.fake_clock_offences(source) == [], how
    _tree(tmp_path, {"tests/component/engine/test_chained.py": source}, [], "fake-clock")
    assert _problems(tmp_path, "fake-clock") == [], how
    one = source.replace("= 0", "= 1").replace("= ZERO", "= 1")
    assert [w for _, w in ratchets.fake_clock_offences(one)] == [
        "asyncio.sleep with a non-zero literal"], how


@pytest.mark.parametrize("source, what", [
    ("import asyncio\ndef g():\n    import json as asyncio\nasync def f():\n    await asyncio.sleep(1)\n",
     "asyncio.sleep with a non-zero literal"),
    ("import asyncio\ndef g():\n    import json as asyncio\nsnooze = asyncio.sleep\n",
     "asyncio.sleep used other than as a direct call"),
    ("from asyncio import sleep\ndef g():\n    from os import sleep\nasync def f():\n    await sleep(delay=2)\n",
     "asyncio.sleep with a non-zero literal"),
    ("import time\ndef g():\n    import json as time\ndef test_x():\n    time.sleep(1)\n", "time.sleep"),
])
def test_an_unrelated_import_of_the_same_name_does_not_hide_the_alias(source, what):
    assert [w for _, w in ratchets.fake_clock_offences(source)] == [what]


@pytest.mark.parametrize("delay", ["d", "delay=d"])
@pytest.mark.parametrize("how, source", [
    ("module name bound once to a form B name, read in a function",
     "ZERO = 0\nd = ZERO\nasync def f():\n    await asyncio.sleep({})\n"),
    ("module name bound once to a form B name, read at module level",
     "ZERO = 0\nd = ZERO\nasyncio.sleep({})\n"),
    ("module name bound once to a literal, another scope binding it locally",
     "d = 0\ndef g(d):\n    pass\nasync def f():\n    await asyncio.sleep({})\n"),
    ("a closure over a form C name", "def outer():\n    d = 0\n    async def f():\n"
     "        await asyncio.sleep({})\n    return f\n"),
])
def test_form_c_holds_in_the_module_scope_and_in_an_enclosing_function(tmp_path, how, source, delay):
    source = "import asyncio\n" + source.format(delay)
    assert ratchets.fake_clock_offences(source) == [], how
    _tree(tmp_path, {"tests/component/engine/test_form_c.py": source}, [], "fake-clock")
    assert _problems(tmp_path, "fake-clock") == [], how


# Each part of a scope node that Python evaluates where the node stands: a default, a
# decorator, an annotation, a class base or keyword, a comprehension's first iterable. `{}`
# is the sleep call. In the outer function `delay` is the parameter of `outer(delay)`, and
# inside the scope node it is bound to 0, so a scan that looked the name up in the node's own
# scope would call `outer(0.5)` zero.
_OUTSIDE = [
    ("default", "    def inner(x={}):\n        delay = 0\n"),
    ("keyword-only default", "    def inner(*, x={}):\n        delay = 0\n"),
    ("async function default", "    async def inner(x={}):\n        delay = 0\n"),
    ("lambda default", "    return lambda x={}, delay=0: delay\n"),
    ("decorator", "    @{}\n    def inner():\n        delay = 0\n"),
    ("parameter annotation", "    def inner(x: {}):\n        delay = 0\n"),
    ("return annotation", "    def inner() -> {}:\n        delay = 0\n"),
    ("class decorator", "    @{}\n    class C:\n        delay = 0\n"),
    ("class base", "    class C({}):\n        delay = 0\n"),
    ("class keyword", "    class C(metaclass={}):\n        delay = 0\n"),
    ("comprehension first iterable", "    return [delay for delay in {}]\n"),
    ("generator first iterable", "    return (delay for delay in {})\n"),
]


@pytest.mark.parametrize("how, body", _OUTSIDE)
@pytest.mark.parametrize("call", ["asyncio.sleep(delay)", "asyncio.sleep(delay=delay)"])
def test_a_name_in_a_default_decorator_annotation_base_or_first_iterable_is_read_outside(
        tmp_path, how, body, call):
    source = "import asyncio\n\n\ndef outer(delay):\n" + body.format(call)
    _tree(tmp_path, {"tests/component/engine/test_outside.py": source}, [], "fake-clock")
    problems = _problems(tmp_path, "fake-clock")
    assert len(problems) == 1, (how, problems)
    assert "asyncio.sleep with a delay the scan cannot prove zero" in problems[0], how
    # and with `delay` provably zero in the outer function the same spelling passes, so it is
    # the enclosing scope the name was looked up in
    zero = "import asyncio\n\n\ndef outer():\n    delay = 0\n" + body.format(call).replace(
        "delay = 0", "delay = 1").replace("delay=0", "delay=1")
    assert ratchets.fake_clock_offences(zero) == [], how


def test_a_walrus_in_a_default_binds_in_the_enclosing_scope():
    source = ("import asyncio\n\n\nasync def outer():\n    delay = 0\n"
              "    def inner(x=(delay := 0.5)):\n        pass\n    await asyncio.sleep(delay)\n")
    assert [w for _, w in ratchets.fake_clock_offences(source)] == [
        "asyncio.sleep with a delay the scan cannot prove zero"]


# --- an unprovable delay is flagged (steer 004) -----------------------------

# One row per kind of expression that is neither form A, B nor C. `cls` is the `ast.expr`
# class the row stands for, `header` the function it is planted in, `prelude` the lines before
# it, and `expr` is planted as the delay, positionally and as `delay=`.
_ROWS = [
    # (cls, expr, header, prelude)
    ("Constant", "True", None, ""), ("Constant", "1j", None, ""), ("Constant", "'0'", None, ""),
    ("Constant", "None", None, ""), ("Constant", "...", None, ""), ("Constant", "b'0'", None, ""),
    ("UnaryOp", "-True", None, ""), ("UnaryOp", "not 0", None, ""), ("UnaryOp", "~0", None, ""),
    ("UnaryOp", "- -0", None, ""), ("UnaryOp", "-(0, 0.5)[False]", None, ""),
    ("BoolOp", "0 or 0", None, ""), ("BoolOp", "0.5 and 0", None, ""), ("BoolOp", "a or 0", None, ""),
    ("NamedExpr", "(x := 0)", None, ""),
    ("BinOp", "1 - 1", None, ""), ("BinOp", "0 * 5", None, ""), ("BinOp", "0.5 * 0", None, ""),
    ("Lambda", "(lambda: 0)", None, ""),
    ("IfExp", "0 if a else 0", None, ""), ("IfExp", "0 if True else 1", None, ""),
    ("Dict", "{}", None, ""), ("Dict", "{'delay': 0}", None, ""),
    ("Set", "{0}", None, ""),
    ("ListComp", "[0 for _ in a]", None, ""), ("SetComp", "{0 for _ in a}", None, ""),
    ("DictComp", "{0: 0 for _ in a}", None, ""), ("GeneratorExp", "(0 for _ in a)", None, ""),
    ("Await", "(await a)", "async def f(a, kw):", ""),
    ("Yield", "(yield)", "def f(a, kw):", ""),
    ("YieldFrom", "(yield from a)", "def f(a, kw):", ""),
    ("Compare", "0 == 0", None, ""), ("Compare", "0 < 1", None, ""),
    ("Call", "int(0)", None, ""), ("Call", "float('0')", None, ""), ("Call", "a()", None, ""),
    ("JoinedStr", "f'{0}'", None, ""), ("FormattedValue", "f'{0}'", None, ""),
    ("Attribute", "a.b", None, ""), ("Attribute", "asyncio.sleep.__defaults__", None, ""),
    ("Subscript", "(0, 0.5)[True]", None, ""), ("Subscript", "(0, 0.5)[0]", None, ""),
    ("Subscript", "(0, *(0.625,))[True]", None, ""), ("Subscript", "[*{0.375, 0.375}, 0][False]", None, ""),
    ("Subscript", "a[0]", None, ""), ("Subscript", "{'delay': 0}['delay']", None, ""),
    ("Slice", "(0,)[0:1]", None, ""),
    ("List", "[0]", None, ""), ("Tuple", "(0,)", None, ""), ("Tuple", "(0, 0.5)", None, ""),
    # a name that is neither form B nor form C
    ("Name", "a", None, ""), ("Name", "kw", None, ""),
    ("Name", "d", None, "d = 0\nd = 0"), ("Name", "d", None, "d = 0\nd += 0"),
]
if hasattr(ast, "TemplateStr"):  # Python 3.14: template strings
    _ROWS += [("TemplateStr", "t'{0}'", None, ""), ("Interpolation", "t'{0}'", None, "")]

# Unpacking at the call site is never provable, so these are whole argument lists.
_ARGUMENT_LISTS = [
    ("Starred", "*args"), ("Starred", "*[0]"), ("Starred", "*(), 0"), ("Starred", "0, *a"),
    ("Starred", "*(), delay=0"), ("Starred", "*a, delay=0"),
    (None, "**kw"), (None, "**{'delay': 0}"), (None, "delay=0, **kw"), (None, "**dict(delay=0)"),
    (None, "**{'delay': 0}, **{'delay': 1}"), (None, "**{'delay': 0, 'delay': 0}"),
    (None, "0, **kw"), (None, "**{'result': 3}"),
]


def _row_sources():
    for cls, expr, header, prelude in _ROWS:
        for how, call in (("positional", expr), ("keyword", f"delay={expr}")):
            body = (prelude + "\n" if prelude else "") + f"asyncio.sleep({call})"
            yield pytest.param(cls, expr, _sleeping(body, header or "async def f(a, kw):"),
                               id=f"{cls}-{expr}-{how}")


@pytest.mark.parametrize("cls, expr, source", list(_row_sources()))
def test_an_unprovable_delay_is_flagged_in_an_unallowlisted_module(tmp_path, cls, expr, source):
    delay = ast.parse(expr, mode="eval").body
    assert cls in {type(n).__name__ for n in ast.walk(delay)}, f"the row names {cls}, {expr} has none"
    _tree(tmp_path, {"tests/component/engine/test_unprovable.py": source}, [], "fake-clock")
    problems = _problems(tmp_path, "fake-clock")
    assert len(problems) == 1, problems
    assert problems[0].startswith("tests/component/engine/test_unprovable.py:")
    assert "asyncio.sleep with a" in problems[0] and "and the module is not on the fake-clock allowlist" in problems[0]


@pytest.mark.parametrize("cls, arguments", _ARGUMENT_LISTS)
def test_unpacking_at_the_call_site_is_flagged_in_an_unallowlisted_module(tmp_path, cls, arguments):
    source = _sleeping(f"asyncio.sleep({arguments})")
    if cls is not None:
        call = ast.parse(f"f({arguments})", mode="eval").body
        assert cls in {type(n).__name__ for n in ast.walk(call)}
    _tree(tmp_path, {"tests/unit/test_unpack.py": source}, [], "fake-clock")
    problems = _problems(tmp_path, "fake-clock")
    assert len(problems) == 1 and "asyncio.sleep with a" in problems[0], problems


@pytest.mark.parametrize("source", [
    "import asyncio\nnap = asyncio.sleep\n",
    "import asyncio\n\n\ndef f(loop):\n    loop.call_soon(asyncio.sleep, 0)\n",
    "from asyncio import sleep\n\n\ndef f(run):\n    run(sleep)\n",
    "from asyncio import sleep as nap\n\nrunner = [nap]\n",
    "import functools\nimport asyncio\n\nnap = functools.partial(asyncio.sleep, 0)\n",
    "import functools\nimport asyncio\n\n\ndef f(run):\n    run(functools.partial(asyncio.sleep))\n",
    "import asyncio.tasks\n\n\ndef f(run):\n    run(asyncio.tasks.sleep)\n",
])
def test_a_use_of_asyncio_sleep_that_is_not_a_call_is_flagged(tmp_path, source):
    _tree(tmp_path, {"tests/component/engine/test_alias.py": source}, [], "fake-clock")
    problems = _problems(tmp_path, "fake-clock")
    assert problems and all("asyncio.sleep used other than as a direct call" in p for p in problems), problems


@pytest.mark.parametrize("source", [
    "import asyncio\n\n\ndef f(fake):\n    asyncio.sleep = fake\n",
    "import asyncio\n\n\ndef f(monkeypatch, fake):\n    monkeypatch.setattr(asyncio, 'sleep', fake)\n",
])
def test_replacing_asyncio_sleep_is_not_a_use_of_it(source):
    assert ratchets.fake_clock_offences(source) == []


def _expr_classes() -> set[str]:
    """Every `ast.expr` subclass of the running Python (the deprecated Constant aliases left
    out, they are Constant)."""
    found: set[str] = set()
    todo = list(ast.expr.__subclasses__())
    while todo:
        cls = todo.pop()
        found.add(cls.__name__)
        if cls is not ast.Constant:
            todo.extend(cls.__subclasses__())
    return found


def test_every_expression_class_of_the_running_python_is_a_form_or_a_row_of_the_table():
    """A new `ast.expr` subclass (a Python upgrade) is neither silently legal nor silently
    uncovered: it must be one of forms A to C or get a row above."""
    forms = {"Constant", "UnaryOp", "Name"}  # form A (with Constant, UnaryOp) and B or C (Name)
    rows = {cls for cls, *_ in _ROWS} | {cls for cls, _ in _ARGUMENT_LISTS if cls}
    uncovered = _expr_classes() - forms - rows
    assert not uncovered, f"add a row to _ROWS for {sorted(uncovered)}"
    # and the forms stay the only legal ones: each class named by a row is flagged above, so a
    # row for a form class (Constant, UnaryOp, Name) only plants its unprovable spelling.
    assert rows - _expr_classes() == set()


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
