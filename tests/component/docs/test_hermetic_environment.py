"""The hermetic environment (PRD C): one autouse fixture in tests/conftest.py gives each test its
own `$HOME`, clears every `RALPHD_*` variable and the notifier URL, and points the registry,
config and task-record directories into the test's own temp dir. It replaces three fixtures
that each did a part of that (named in the commit that removed them).

The nodes prove it from the outside: a planted unit test and a planted component test run
through the real fixture under an outer environment seeded with a `RALPHD_*` variable and the
notifier URL, a component test plants sentinel files in a fake real `$HOME` and the fixture hides
them, a write to `~` lands in the temp home, and the one opt-out marker (`ambient`) is honoured
only at tests/e2e/ and is a guard failure below it, shown by a planted component module.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests import tier_layers
from tests.conftest import AMBIENT_ENVIRON, HermeticEnv
from tests.hermetic_probe import run_planted


pytest_plugins = ["pytester"]

REPO = Path(__file__).resolve().parents[3]
PROBE = "RALPHD_PLANTED_PROBE"
NOTIFIER = "RALPHD_NOTIFIER_URL"

# The assertions both planted layers run. `OUTER_HOME` is the HOME the outer test seeded.
HERMETIC_BODY = '''
import os
from pathlib import Path

import pytest

from ralphd.cli import main as cli_main
from ralphd.engine import config as config_mod
from ralphd.engine import loop as loop_mod
from ralphd.engine import privsep

OUTER_HOME = {outer_home!r}
SEEN = []


def _inside(path, root):
    return Path(path).resolve().is_relative_to(Path(root).resolve())


def test_{layer}_environment_is_hermetic(hermetic_environment, tmp_path_factory):
    env = hermetic_environment
    assert env is not None
    assert _inside(env.root, tmp_path_factory.getbasetemp())
    assert _inside(os.environ["HOME"], env.root) and os.environ["HOME"] != OUTER_HOME
    assert Path("~").expanduser() == env.home
    assert "{probe}" not in os.environ
    assert "{notifier}" not in os.environ
    assert not [n for n in os.environ if n.startswith("RALPHD_") and n not in (
        "RALPHD_CONFIG_DIR", privsep.TASK_RECORD_DIR_ENV)]
    assert _inside(cli_main.registry(), env.root)
    assert _inside(config_mod.CONFIG_DIR, env.root) and _inside(loop_mod.CONFIG_DIR, env.root)
    assert _inside(os.environ["RALPHD_CONFIG_DIR"], env.root)
    assert _inside(os.environ[privsep.TASK_RECORD_DIR_ENV], env.root)
    assert privsep.task_record_dir() is None
    SEEN.append(env.root)


def test_{layer}_each_test_gets_its_own_directory(hermetic_environment):
    assert hermetic_environment.root not in SEEN
'''


def _seed_outer(monkeypatch, tmp_path: Path) -> str:
    outer_home = tmp_path / "outer-home"
    outer_home.mkdir()
    monkeypatch.setenv("HOME", str(outer_home))
    monkeypatch.setenv(PROBE, "must-not-be-seen")
    monkeypatch.setenv(NOTIFIER, "http://127.0.0.1:9/notify")
    return str(outer_home)


def test_a_planted_unit_test_and_a_planted_component_test_run_in_a_hermetic_environment(
        pytester, monkeypatch, tmp_path):
    outer_home = _seed_outer(monkeypatch, tmp_path)
    assert os.environ[PROBE] and os.environ[NOTIFIER]  # the outer environment really is seeded
    for layer, where in (("unit", "tests/unit/test_planted_unit.py"),
                         ("component", "tests/component/engine/test_planted_component.py")):
        body = HERMETIC_BODY.format(layer=layer, outer_home=outer_home, probe=PROBE,
                                    notifier=NOTIFIER)
        result = run_planted(pytester, where, body)
        result.assert_outcomes(passed=2)


def test_a_write_to_tilde_from_a_component_test_lands_in_the_temp_home(hermetic_environment):
    name = "hermetic-write-probe.txt"
    Path("~").expanduser().joinpath(name).write_text("written through ~", encoding="utf-8")
    assert (hermetic_environment.home / name).read_text(encoding="utf-8") == "written through ~"
    real_home = Path(AMBIENT_ENVIRON["HOME"])
    assert not (real_home / name).exists()
    assert real_home.resolve() not in (hermetic_environment.home.resolve(),
                                       *hermetic_environment.home.resolve().parents)


SENTINEL_BODY = '''
from pathlib import Path

from ralphd.cli import main as cli_main

FAKE_REAL_HOME = Path({fake_home!r})


def test_component_the_fake_real_home_is_hidden(hermetic_environment):
    assert Path.home() != FAKE_REAL_HOME
    assert not (Path.home() / ".pi").exists()
    assert not (Path("~/.pi/agent/skills").expanduser() / "sentinel-skill").exists()
    assert not (cli_main.registry() / "runs" / "sentinel-run").exists()
    assert not (cli_main.registry() / "config.yaml").exists()
    # a write through the hidden home never reaches the fake real one
    (Path.home() / ".pi").mkdir()
    (Path.home() / ".pi" / "planted.txt").write_text("x")
    assert not (FAKE_REAL_HOME / ".pi" / "planted.txt").exists()
'''


def test_sentinel_files_in_a_fake_real_home_are_hidden_from_a_component_test(
        pytester, monkeypatch, tmp_path):
    fake_home = tmp_path / "fake-real-home"
    sentinels = {
        ".pi/agent/skills/sentinel-skill/SKILL.md": "sentinel skill",
        ".ralphd/runs/sentinel-run/status.json": "{}",
        ".ralphd/config.yaml": "image: sentinel\n",
    }
    for rel, text in sentinels.items():
        path = fake_home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))
    result = run_planted(pytester, "tests/component/cli/test_planted_sentinels.py",
                         SENTINEL_BODY.format(fake_home=str(fake_home)))
    result.assert_outcomes(passed=1)
    for rel, text in sentinels.items():  # the fixture hid them and left them alone
        assert (fake_home / rel).read_text(encoding="utf-8") == text
    assert not (fake_home / ".pi" / "planted.txt").exists()


AMBIENT_BODY = '''
import os

import pytest

pytestmark = pytest.mark.ambient


def test_{layer}_ambient_marked_test():
    assert (os.environ["HOME"] == {outer_home!r}) is {ambient}
    assert (os.environ.get("{probe}") == "must-not-be-seen") is {ambient}
    assert (os.environ.get("PYTHONUSERBASE") == {userbase!r}) is {ambient}
'''


@pytest.mark.parametrize("layer, where, sees_ambient", [
    ("e2e", "tests/e2e/test_planted_ambient_e2e.py", True),
    ("component", "tests/component/engine/test_planted_ambient_component.py", False),
])
def test_the_ambient_marker_is_honoured_at_e2e_and_ignored_below_it(
        pytester, monkeypatch, tmp_path, layer, where, sees_ambient):
    outer_home = _seed_outer(monkeypatch, tmp_path)
    monkeypatch.setenv("PYTHONUSERBASE", "/ambient/userbase-sentinel")
    body = AMBIENT_BODY.format(layer=layer, outer_home=outer_home, probe=PROBE,
                               userbase="/ambient/userbase-sentinel", ambient=sees_ambient)
    result = run_planted(pytester, where, body)
    if sees_ambient:
        result.assert_outcomes(passed=1)
    else:
        # The body still ran under the hermetic environment (its assertions passed), and the
        # runtime backstop then fails the test in teardown, naming its module.
        result.assert_outcomes(passed=1, errors=1)
        result.stdout.fnmatch_lines([f"*{where}: carries the `ambient` marker*"])


def test_the_ambient_marker_below_e2e_is_a_guard_failure_naming_the_module(tmp_path):
    planted = {
        "tests/component/engine/test_planted_marked.py": (
            "import pytest\n\n\n@pytest.mark.ambient\ndef test_x():\n    pass\n"),
        "tests/unit/test_planted_marked_unit.py": (
            "import pytest\n\npytestmark = [pytest.mark.ambient]\n\n\ndef test_y():\n    pass\n"),
        "tests/e2e/test_planted_marked_e2e.py": (
            "import pytest\n\npytestmark = pytest.mark.ambient\n\n\ndef test_z():\n    pass\n"),
    }
    for rel, source in planted.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    problems = tier_layers.ambient_marker_problems(tmp_path)
    assert len(problems) == 2, problems
    assert any(p.startswith("tests/component/engine/test_planted_marked.py:4:") for p in problems)
    assert any(p.startswith("tests/unit/test_planted_marked_unit.py:3:") for p in problems)
    assert not any("test_planted_marked_e2e" in p for p in problems)


AMBIENT_SPELLINGS = {
    # the review finding's own case: a direct import of the marker generator
    "direct_import": "from pytest import mark\n\n\n@mark.ambient\ndef test_x():\n    pass\n",
    "aliased_import": "from pytest import mark as m\n\n\n@m.ambient\ndef test_x():\n    pass\n",
    "aliased_module": "import pytest as pt\n\n\n@pt.mark.ambient\ndef test_x():\n    pass\n",
    "alias_of_mark": "import pytest\n\nm = pytest.mark\npytestmark = m.ambient\n",
    "alias_chain": "import pytest\n\na = pytest.mark\nb = a\npytestmark = [b.ambient]\n",
    "module_alias_assigned": "import pytest\n\npt = pytest\npytestmark = pt.mark.ambient\n",
    "getattr_spelling": "import pytest\n\npytestmark = getattr(pytest.mark, 'ambient')\n",
    "parametrize_marks": (
        "import pytest\nfrom pytest import mark\n\n\n@pytest.mark.parametrize('v', "
        "[pytest.param(1, marks=mark.ambient)])\ndef test_x(v):\n    pass\n"),
    "dynamic_add_marker": (
        "def test_x(request):\n    request.node.add_marker('ambient')\n"),
    "dynamic_applymarker": (
        "def test_x(request):\n    request.applymarker('ambient')\n"),
    "hand_built_marker": (
        "from _pytest.mark import MarkDecorator, Mark\n\n"
        "pytestmark = MarkDecorator(Mark('ambient', (), {}, _ispytest=True))\n"),
    "internal_generator": (
        "from _pytest.mark import MARK_GEN as g\n\npytestmark = g.ambient\n"),
    # the second review's cases: the marker name as a keyword, the generator through getattr
    "add_marker_keyword": (
        "def test_x(request):\n    request.node.add_marker(marker='ambient')\n"),
    "getattr_generator": (
        "import pytest\n\nmarks = getattr(pytest, 'mark')\n\n\n@marks.ambient\n"
        "def test_x():\n    pass\n"),
    # the same rule, reached by spellings neither review named
    "applymarker_keyword_from_a_name": (
        "WHICH = 'AMBIENT'.lower()\n\n\ndef test_x(request):\n"
        "    request.applymarker(marker=WHICH)\n"),
    "hand_built_marker_by_keyword": (
        "from pytest import Mark, MarkDecorator\n\npytestmark = MarkDecorator("
        "Mark(name='ambient', args=(), kwargs={}, _ispytest=True), _ispytest=True)\n"),
    "marker_name_in_a_variable": (
        "import pytest\n\nNAME = 'ambient'\npytestmark = getattr(pytest.mark, NAME)\n"),
    "marker_name_concatenated": (
        "import pytest\n\npytestmark = getattr(pytest.mark, 'amb' + 'ient')\n"),
    "marker_name_formatted": (
        "import pytest\n\nA = 'amb'\npytestmark = getattr(pytest.mark, f'{A}ient')\n"),
    "generator_dunder_getattr": (
        "import pytest\n\npytestmark = pytest.mark.__getattr__('ambient')\n"),
    "importlib_import_module": (
        "import importlib\n\npytestmark = importlib.import_module('pytest').mark.ambient\n"),
    "dunder_import": "pytestmark = __import__('pytest').mark.ambient\n",
    "sys_modules": "import sys\n\npytestmark = sys.modules['pytest'].mark.ambient\n",
    "module_namespace": "import pytest\n\npytestmark = vars(pytest)['mark'].ambient\n",
    "module_dict": "import pytest\n\npytestmark = pytest.__dict__['mark'].ambient\n",
    "fresh_generator": (
        "import pytest\n\npytestmark = pytest.MarkGenerator(_ispytest=True).ambient\n"),
    "attrgetter": (
        "import operator\nimport pytest\n\n"
        "pytestmark = operator.attrgetter('mark.ambient')(pytest)\n"),
    "generator_as_a_default": (
        "import pytest\n\n\ndef test_x(request, m=pytest.mark):\n"
        "    request.applymarker(m.ambient)\n"),
    "tuple_unpacking": "import pytest\n\na, b = pytest, 1\npytestmark = a.mark.ambient\n",
    "walrus": "import pytest\n\npytestmark = [(m := pytest.mark).slow, m.ambient]\n",
}


@pytest.mark.parametrize("spelling", sorted(AMBIENT_SPELLINGS))
@pytest.mark.parametrize("rel", [
    "tests/component/engine/test_planted_spelling.py", "tests/unit/test_planted_spelling_unit.py"])
def test_the_ambient_marker_guard_sees_every_spelling_below_e2e_and_names_the_module(
        tmp_path, spelling, rel):
    path = tmp_path / rel
    path.parent.mkdir(parents=True)
    path.write_text(AMBIENT_SPELLINGS[spelling], encoding="utf-8")
    problems = tier_layers.ambient_marker_problems(tmp_path)
    assert len(problems) >= 1, spelling
    assert all(p.startswith(rel + ":") for p in problems), problems


@pytest.mark.parametrize("spelling", sorted(AMBIENT_SPELLINGS))
def test_the_ambient_marker_stays_permitted_at_e2e_whatever_the_spelling(tmp_path, spelling):
    path = tmp_path / "tests/e2e/test_planted_spelling_e2e.py"
    path.parent.mkdir(parents=True)
    path.write_text(AMBIENT_SPELLINGS[spelling], encoding="utf-8")
    assert tier_layers.ambient_marker_problems(tmp_path) == []


@pytest.mark.parametrize("source", [
    # a different marker, an unrelated object with an `ambient` attribute, a local
    # `mark` that is not pytest's, and a comment or string that only mentions the name
    "import pytest\n\npytestmark = pytest.mark.slow\n",
    "class C:\n    ambient = 1\n\n\ndef test_x():\n    assert C.ambient == 1\n",
    "mark = object()\n\n\ndef test_x():\n    assert not hasattr(mark, 'x')\n",
    "# pytest.mark.ambient is for e2e only\nDOC = 'from pytest import mark; mark.ambient'\n",
    "def test_x(request):\n    request.node.add_marker('slow')\n",
    # reading the marker, a different marker through getattr, and the name as a dict key
    "def test_x(request):\n    assert request.node.get_closest_marker('ambient') is None\n",
    "import pytest\n\npytestmark = getattr(pytest.mark, 'slow')\n",
    "D = {'ambient': 1}\n\n\ndef test_x():\n    assert D['ambient']\n",
])
def test_the_ambient_marker_guard_leaves_unrelated_code_alone(tmp_path, source):
    path = tmp_path / "tests/component/engine/test_planted_innocent.py"
    path.parent.mkdir(parents=True)
    path.write_text(source, encoding="utf-8")
    assert tier_layers.ambient_marker_problems(tmp_path) == []


@pytest.mark.parametrize("where, flagged", [
    ("tests/component/engine/conftest.py", True), ("tests/e2e/conftest.py", False)])
def test_a_conftest_below_e2e_that_applies_the_ambient_marker_is_a_guard_failure(
        tmp_path, where, flagged):
    path = tmp_path / where
    path.parent.mkdir(parents=True)
    path.write_text("def pytest_collection_modifyitems(items):\n    for item in items:\n"
                    "        item.add_marker(marker='ambient')\n", encoding="utf-8")
    problems = tier_layers.ambient_marker_problems(tmp_path)
    if flagged:
        assert problems and all(p.startswith(where + ":3:") for p in problems), problems
    else:
        assert problems == []


# A marker name no source analysis works out: it is built at run time.
COMPUTED_AMBIENT = (
    "import pytest\n"
    "\n"
    "\n"
    "def test_computed(request):\n"
    "    request.applymarker(getattr(pytest.mark, ''.join(reversed('tneibma'))))\n")


@pytest.mark.parametrize("where, fails", [
    ("tests/component/engine/test_planted_computed.py", True),
    ("tests/unit/test_planted_computed_unit.py", True),
    ("tests/e2e/test_planted_computed_e2e.py", False),
])
def test_the_runtime_backstop_fails_a_computed_ambient_marker_below_e2e_naming_the_module(
        pytester, where, fails):
    result = run_planted(pytester, where, COMPUTED_AMBIENT)
    # The source guard cannot see this one: the fixture's teardown is what catches it.
    assert tier_layers.ambient_marker_problems(pytester.path) == []
    if fails:
        result.assert_outcomes(passed=1, errors=1)
        result.stdout.fnmatch_lines([f"*{where}: carries the `ambient` marker*"])
    else:
        result.assert_outcomes(passed=1)


@pytest.mark.parametrize("nodeid, has, expected", [
    ("tests/component/cli/test_a.py::test_x[1]", True, "tests/component/cli/test_a.py"),
    ("tests/unit/test_b.py::C::test_y", True, "tests/unit/test_b.py"),
    ("tests/test_flat.py::test_z", True, "tests/test_flat.py"),
    ("tests/e2e/test_c.py::test_x", True, None),
    ("tests/component/cli/test_a.py::test_x", False, None),
])
def test_the_runtime_backstop_names_the_module_below_e2e_only(nodeid, has, expected):
    problem = tier_layers.ambient_marker_runtime_problem(nodeid, has)
    if expected is None:
        assert problem is None
    else:
        assert problem.startswith(expected + ": carries the `ambient` marker")


# Marker names the source analysis cannot work out but pytest applies at collection: the
# guard's collection layer names the module, and a test skipped before its fixtures run still
# fails in its teardown report. The first is the review finding's own probe.
HIDDEN_AMBIENT = {
    "dict_subscript_and_platform_skip": (
        "import sys\n\nimport pytest\nfrom pytest import mark\n\n"
        "MARKER_NAMES = {'environment': 'ambient'}\n"
        "pytestmark = getattr(mark, MARKER_NAMES['environment'])\n\n\n"
        "@pytest.mark.skipif(sys.platform != 'never', reason='platform specific')\n"
        "def test_platform_specific():\n    pass\n"),
    "name_returned_by_a_function": (
        "import pytest\n\n\ndef _name():\n    return ''.join(['amb', 'ient'])\n\n\n"
        "pytestmark = getattr(pytest.mark, _name())\n\n\n"
        "def test_x():\n    pass\n"),
    "unconditional_skip_beside_a_list_item": (
        "import pytest\n\nNAMES = ['slow', 'ambient']\n\n\n"
        "@pytest.mark.skip(reason='later')\n@getattr(pytest.mark, NAMES[1])\n"
        "def test_x():\n    pass\n"),
}


@pytest.mark.parametrize("spelling", sorted(HIDDEN_AMBIENT))
@pytest.mark.parametrize("where, below", [
    ("tests/component/docs/test_planted_mapping.py", True),
    ("tests/unit/test_planted_mapping_unit.py", True),
    ("tests/e2e/test_planted_mapping_e2e.py", False),
])
def test_a_marker_pytest_applies_at_collection_is_caught_below_e2e_whatever_builds_its_name(
        pytester, spelling, where, below):
    result = run_planted(pytester, where, HIDDEN_AMBIENT[spelling])
    problems = tier_layers.ambient_marker_problems(pytester.path)
    outcomes = result.parseoutcomes()
    if below:
        assert len(problems) == 1 and problems[0].startswith(where + ": "), problems
        assert "carries the `ambient` marker at collection" in problems[0]
        # pytest itself fails the run, skipped body or not, naming the module.
        assert result.ret != 0
        assert outcomes.get("errors") == 1, outcomes
        result.stdout.fnmatch_lines([f"*{where}: carries the `ambient` marker*"])
    else:
        assert problems == []
        assert result.ret == 0
        assert "errors" not in outcomes, outcomes


def test_a_marker_a_helper_module_holds_is_named_by_the_collection_layer(pytester):
    # The marker object lives in a module the guard does not scan (not a test module, not a
    # conftest): only pytest's own collection sees that the test carries it.
    helper = pytester.path / "tests" / "component" / "docs" / "planted_marks.py"
    helper.parent.mkdir(parents=True, exist_ok=True)
    helper.write_text("import pytest\n\nLANE = pytest.mark.ambient\n", encoding="utf-8")
    where = "tests/component/docs/test_planted_helper_mark.py"
    result = run_planted(pytester, where, "from planted_marks import LANE\n\npytestmark = LANE\n\n\n"
                                          "def test_x():\n    pass\n")
    problems = tier_layers.ambient_marker_problems(pytester.path)
    assert [p.split(": ", 1)[0] for p in problems] == [where], problems
    result.assert_outcomes(passed=1, errors=1)


def test_a_fixture_that_applies_the_marker_and_then_skips_still_fails_in_teardown(pytester):
    where = "tests/component/engine/test_planted_fixture_skip.py"
    body = ("import pytest\n\n\n@pytest.fixture\ndef lane(request):\n"
            "    request.applymarker(getattr(pytest.mark, ''.join(reversed('tneibma'))))\n"
            "    pytest.skip('no lane here')\n\n\ndef test_x(lane):\n    pass\n")
    result = run_planted(pytester, where, body)
    result.assert_outcomes(skipped=1, errors=1)
    result.stdout.fnmatch_lines([f"*{where}: carries the `ambient` marker*"])


def test_collected_ambient_carriers_reads_markers_from_pytest_itself(tmp_path):
    planted = {
        "tests/unit/test_a.py": ("import pytest\n\nN = {'k': 'ambient'}\n\n\n"
                                 "@getattr(pytest.mark, N['k'])\ndef test_marked():\n    pass\n\n\n"
                                 "def test_plain():\n    pass\n"),
        "tests/unit/test_b.py": "import pytest\n\n\n@pytest.mark.slow\ndef test_other():\n    pass\n",
    }
    for rel, source in planted.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(source, encoding="utf-8")
    assert tier_layers.collected_ambient_carriers(tmp_path, sorted(planted)) == [
        "tests/unit/test_a.py::test_marked"]
    assert tier_layers.collected_ambient_carriers(tmp_path, []) == []
    # The child names the modules' common directory once, never each module (pytest lists a
    # directory again for every module named in it), and still collects exactly the modules
    # asked for: a sibling is never imported, and a module an ignore rule covers -- a conftest's
    # `collect_ignore`, a directory pytest does not recurse into -- is collected as naming it would.
    marked = "import pytest\n\n\n@pytest.mark.ambient\ndef test_marked():\n    pass\n"
    more = {
        "tests/unit/conftest.py": "collect_ignore = ['test_ignored.py']\n",
        "tests/unit/test_ignored.py": marked,
        "tests/unit/build/test_built.py": marked,
        "tests/unit/test_sibling.py": "raise RuntimeError('a sibling was imported')\n" + marked,
        "tests/component/docs/test_other_area.py": marked,
    }
    for rel, source in more.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(source, encoding="utf-8")
    asked = sorted([*planted, "tests/unit/test_ignored.py", "tests/unit/build/test_built.py"])
    assert tier_layers._collect_args(tmp_path, asked) == (["tests/unit"], asked)
    assert tier_layers.collected_ambient_carriers(tmp_path, asked) == [
        "tests/unit/build/test_built.py::test_marked", "tests/unit/test_a.py::test_marked",
        "tests/unit/test_ignored.py::test_marked"]
    across = ["tests/component/docs/test_other_area.py", "tests/unit/test_b.py"]
    assert tier_layers._collect_args(tmp_path, across) == (["tests"], across)
    assert tier_layers.collected_ambient_carriers(tmp_path, across) == [
        "tests/component/docs/test_other_area.py::test_marked"]


# Hooks that put the marker on an item only after pytest_collection_modifyitems has handed its
# items to every plugin: the first is the review finding's own probe (an imported marker in
# pytest_collection_finish), the others are two more ways to run late. The guard's dump is read at
# session finish, so it sees the markers the run would start with, whichever hook set them.
LATE_MARKER_HOOKS = {
    "collection_finish_add_marker": (
        "def pytest_collection_finish(session):\n"
        "    for item in session.items:\n"
        "        if item.nodeid.endswith('::test_late'):\n"
        "            item.add_marker(LANE)\n"),
    "collection_finish_own_markers": (
        "def pytest_collection_finish(session):\n"
        "    for item in session.items:\n"
        "        if item.nodeid.endswith('::test_late'):\n"
        "            item.own_markers.append(LANE.mark)\n"),
    "modifyitems_wrapper_after_every_plugin": (
        "@pytest.hookimpl(hookwrapper=True)\n"
        "def pytest_collection_modifyitems(items):\n"
        "    yield\n"
        "    for item in items:\n"
        "        if item.nodeid.endswith('::test_late'):\n"
        "            item.add_marker(LANE)\n"),
}

LATE_TEST_BODY = (
    "from pathlib import Path\n\n\n"
    "def test_late():\n"
    "    Path(__file__).with_name('body-ran-{tag}.txt').write_text('ran', encoding='utf-8')\n")


@pytest.mark.parametrize("hook", sorted(LATE_MARKER_HOOKS))
def test_an_imported_marker_applied_after_modifyitems_is_named_below_e2e_and_permitted_at_e2e(
        tmp_path, hook):
    tests = tmp_path / "tests"
    (tests / "component" / "engine").mkdir(parents=True)
    (tests / "e2e").mkdir(parents=True)
    (tests / "planted_marks.py").write_text(
        "import pytest\n\nLANE = pytest.mark.ambient\n", encoding="utf-8")
    (tests / "conftest.py").write_text(
        "import pytest\n\nfrom planted_marks import LANE\n\n\n" + LATE_MARKER_HOOKS[hook],
        encoding="utf-8")
    component = "tests/component/engine/test_planted_late.py"
    e2e = "tests/e2e/test_planted_late_e2e.py"
    for rel, tag in ((component, "component"), (e2e, "e2e")):
        (tmp_path / rel).write_text(LATE_TEST_BODY.format(tag=tag), encoding="utf-8")
    assert tier_layers.collected_ambient_carriers(tmp_path, [component, e2e]) == [
        component + "::test_late", e2e + "::test_late"]
    problems = tier_layers.ambient_marker_problems(tmp_path)
    assert [p.split(": ", 1)[0] for p in problems] == [component], problems
    assert "carries the `ambient` marker at collection" in problems[0]
    assert not any(p.startswith(e2e) for p in problems)
    # A collect-only guard never starts a test body.
    assert sorted(path.name for path in tmp_path.rglob("body-ran-*.txt")) == []


def test_no_test_module_below_e2e_carries_the_ambient_marker():
    assert tier_layers.ambient_marker_problems(REPO) == []


def test_the_fixture_is_the_one_root_fixture_and_the_replaced_ones_are_gone():
    import ast

    tree = ast.parse((REPO / "tests" / "conftest.py").read_text(encoding="utf-8"))
    defined = {n.name for n in ast.walk(tree)
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    assert "hermetic_environment" in defined
    assert not defined & {"_isolate_ambient_home_in_process", "_scrub_notifier_env_in_process",
                          "_isolate_ambient_task_record_dir"}
    assert isinstance(HermeticEnv, type)
