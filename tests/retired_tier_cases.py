"""The retired-tier guard's regression cases, shared by its component test and its e2e check.

Each case is a tracked file as a repository would carry it. The retired tier names are written as
`{F}` and `{S}` (and `{FA}`/`{ST}`, the halves of the first), so this module itself neither selects by
them nor declares them; `expand` puts them back. What the guard must answer is never written down by
hand. The e2e node `test_the_retired_tier_cases_match_real_bash_and_real_pytest` derives it again
for every case from the real tools and fails when this table disagrees:

* a shell case (`ShellCase`) records `argv`, the words real bash makes of its one command (`expand`ed;
  a quoted string may span lines), and
  `names`, the retired names real pytest's selection depends on: `pytest --collect-only -m <expr>`
  over items that carry or lack each marker, in every combination with the lanes, selects a
  different set because of the name. A name used only as a keyword argument or its value
  (`docker(mode='<name>')`) changes nothing, so it is not in `names`;
* a config case (`ConfigCase`) records `names`, the retired names real `pytest --markers` lists
  as registered by the files.

The guard rejects exactly the cases with names, and its own decoding of a shell line equals bash's.
"""
from __future__ import annotations

from dataclasses import dataclass

FAST = "fa" + "st"
SMOKE = "smo" + "ke"
_NAMES = {"{F}": FAST, "{S}": SMOKE, "{FA}": FAST[:2], "{ST}": FAST[2:]}


def expand(text: str) -> str:
    for placeholder, value in _NAMES.items():
        text = text.replace(placeholder, value)
    return text


@dataclass(frozen=True)
class ShellCase:
    """A tracked shell recipe holding one command, and what the real tools make of it."""
    name: str
    text: str
    argv: tuple[str, ...]
    names: tuple[str, ...]
    option: str = "-m"  # `-m` selects; `-o` registers markers (the oracle then lists them)


@dataclass(frozen=True)
class ConfigCase:
    """A tracked pytest configuration file and the retired markers pytest registers from it."""
    name: str
    rel: str
    text: str
    names: tuple[str, ...]


SHELL_CASES: tuple[ShellCase, ...] = (
    ShellCase('a single-line selection of the first retired tier',
              'pytest -m {F}\n',
              ('pytest', '-m', '{F}'), ('{F}',)),
    ShellCase('a single-line selection of the second, after another flag',
              'pytest -q -m {S}\n',
              ('pytest', '-q', '-m', '{S}'), ('{S}',)),
    ShellCase('a quoted expression',
              "pytest -m 'not docker and {F}'\n",
              ('pytest', '-m', 'not docker and {F}'), ('{F}',)),
    ShellCase('the flag across a continuation line',
              'pytest -q \\\n    -m {S} \\\n    -x\n',
              ('pytest', '-q', '-m', '{S}', '-x'), ('{S}',)),
    ShellCase('the expression across a continuation line',
              "pytest -m \\\n  '{F}'\n",
              ('pytest', '-m', '{F}'), ('{F}',)),
    ShellCase('a word split over a continuation line',
              'pytest -m {FA}\\\n{ST}\n',
              ('pytest', '-m', '{F}'), ('{F}',)),
    ShellCase('the flag split over a continuation line',
              'pytest -\\\nm {S}\n',
              ('pytest', '-m', '{S}'), ('{S}',)),
    ShellCase('a quoted expression split over a continuation line',
              'pytest -m "not docker and \\\n    {F}"\n',
              ('pytest', '-m', 'not docker and     {F}'), ('{F}',)),
    ShellCase('an ANSI-C quoted flag',
              "pytest $'-\\x6d' {S}\n",
              ('pytest', '-m', '{S}'), ('{S}',)),
    ShellCase('an ANSI-C quoted flag and expression',
              "pytest $'-\\x6d' $'not {FA}\\x73t'\n",
              ('pytest', '-m', 'not {F}'), ('{F}',)),
    ShellCase('a flag from adjacent quoted fragments',
              'pytest \'-\'"m" {F}\n',
              ('pytest', '-m', '{F}'), ('{F}',)),
    ShellCase('a flag from an escaped letter',
              'pytest -\\m {S}\n',
              ('pytest', '-m', '{S}'), ('{S}',)),
    ShellCase('a quoted flag with an attached expression',
              'pytest "-m"{F}\n',
              ('pytest', '-m{F}'), ('{F}',)),
    ShellCase('an attached expression',
              'pytest -m{S}\n',
              ('pytest', '-m{S}'), ('{S}',)),
    ShellCase('a flag combined after a value-less flag',
              'pytest -qm {F}\n',
              ('pytest', '-qm', '{F}'), ('{F}',)),
    ShellCase('a negation',
              "pytest -m 'not {S}'\n",
              ('pytest', '-m', 'not {S}'), ('{S}',)),
    ShellCase('a parenthesised or',
              "pytest -m '(docker or {F})'\n",
              ('pytest', '-m', '(docker or {F})'), ('{F}',)),
    ShellCase('a name before a keyword argument value',
              'pytest -m "docker(mode=\'x\') or not {F}"\n',
              ('pytest', '-m', "docker(mode='x') or not {F}"), ('{F}',)),
    ShellCase('a name after a call with keywords',
              'pytest -m "docker(mode=\'{F}\', level=2) or {S}"\n',
              ('pytest', '-m', "docker(mode='{F}', level=2) or {S}"), ('{S}',)),
    ShellCase('a retired marker with keyword arguments',
              'pytest -m "{F}(x=1)"\n',
              ('pytest', '-m', '{F}(x=1)'), ('{F}',)),
    ShellCase('a name in the middle of an expression',
              "pytest -m 'docker and ({S} or browser)'\n",
              ('pytest', '-m', 'docker and ({S} or browser)'), ('{S}',)),
    ShellCase('python -m pytest',
              'python -m pytest -q -m {F}\n',
              ('python', '-m', 'pytest', '-q', '-m', '{F}'), ('{F}',)),
    ShellCase('a keyword value only',
              'pytest -m "docker(mode=\'{F}\')"\n',
              ('pytest', '-m', "docker(mode='{F}')"), ()),
    ShellCase('a keyword value in double quotes',
              'pytest -m \'docker(mode="{S}")\'\n',
              ('pytest', '-m', 'docker(mode="{S}")'), ()),
    ShellCase('a keyword name only',
              'pytest -m "docker({F}=1)"\n',
              ('pytest', '-m', 'docker({F}=1)'), ()),
    ShellCase('a keyword name and value',
              'pytest -m "browser({S}=\'{F}\')"\n',
              ('pytest', '-m', "browser({S}='{F}')"), ()),
    ShellCase('keywords after a negated lane',
              'pytest -m "nightly and not docker(mode=\'{S}\')"\n',
              ('pytest', '-m', "nightly and not docker(mode='{S}')"), ()),
    ShellCase('keywords across a continuation line',
              'pytest -m "docker(mode=\'{F}\', \\\n    level=1)"\n',
              ('pytest', '-m', "docker(mode='{F}',     level=1)"), ()),
    ShellCase('quoted fragments of one keyword value that hold the flag',
              "pytest -m \"docker(mode='\"'-m'\\ '{F}'\"')\"\n",
              ('pytest', '-m', "docker(mode='-m {F}')"), ()),
    ShellCase('quoted fragments of keyword values that hold the flag and a comma',
              "pytest -m \"docker(mode='\"'-m'\"', x='{S}')\"\n",
              ('pytest', '-m', "docker(mode='-m', x='{S}')"), ()),
    ShellCase('a keyword value spanning a newline, then a name',
              "pytest -m \"docker(mode='x\n') or {S}\"\n",
              ('pytest', '-m', "docker(mode='x\n') or {S}"), ('{S}',)),
    ShellCase('a keyword value spanning a newline that holds the flag and a name',
              "pytest -m \"docker(mode='a\n-m {F}')\"\n",
              ('pytest', '-m', "docker(mode='a\n-m {F}')"), ()),
    ShellCase('a double-quoted keyword value spanning a newline inside single quotes',
              "pytest -m 'nightly and not docker(mode=\"\n\") and not {F}'\n",
              ('pytest', '-m', 'nightly and not docker(mode="\n") and not {F}'), ('{F}',)),
    ShellCase('an escaped substitution opener in a keyword value',
              "pytest -m \"docker(mode='\\$(printf %s -m {F})')\"\n",
              ('pytest', '-m', "docker(mode='$(printf %s -m {F})')"), ()),
    ShellCase('escaped backticks in a keyword value',
              "pytest -m \"docker(mode='\\`printf %s -m {S}\\`')\"\n",
              ('pytest', '-m', "docker(mode='`printf %s -m {S}`')"), ()),
    ShellCase('a substitution whose output holds the flag in a keyword value',
              "pytest -m \"docker(mode='$(printf %s -m {F})')\"\n",
              ('pytest', '-m', "docker(mode='-m{F}')"), ()),
    ShellCase('an echo substitution whose output holds the flag in a keyword value',
              "pytest -m \"docker(mode='$(echo -m {S})')\"\n",
              ('pytest', '-m', "docker(mode='-m {S}')"), ()),
    ShellCase('a substitution that yields the flag',
              'pytest $(printf %s -m) {F}\n',
              ('pytest', '-m', '{F}'), ('{F}',)),
    ShellCase('a quoted substitution that yields the expression',
              'pytest -m "$(printf %s {S})"\n',
              ('pytest', '-m', '{S}'), ('{S}',)),
    ShellCase('a backtick substitution split into the flag and the expression',
              "pytest `printf '%s ' -m {S}`\n",
              ('pytest', '-m', '{S}'), ('{S}',)),
    ShellCase('an active lane',
              'pytest -m docker\n',
              ('pytest', '-m', 'docker'), ()),
    ShellCase('lanes with negations',
              "pytest -m 'not docker and not browser and not nightly'\n",
              ('pytest', '-m', 'not docker and not browser and not nightly'), ()),
    ShellCase('a name split by quotes',
              "pytest -m dock'er'\n",
              ('pytest', '-m', 'docker'), ()),
    ShellCase('a name split over a continuation line',
              'pytest -m dock\\\ner\n',
              ('pytest', '-m', 'docker'), ()),
    ShellCase('a layer',
              'pytest -q -m unit\n',
              ('pytest', '-q', '-m', 'unit'), ()),
    ShellCase('a retired name in another word',
              'echo {F} {S}\n',
              ('echo', '{F}', '{S}'), ()),
    ShellCase('a retired name registered on the command line',
              'pytest -o markers={F}\n',
              ('pytest', '-o', 'markers={F}'), ('{F}',), '-o'),
    ShellCase('a retired name registered after a flag',
              "pytest -q -o $'markers=docker\\n{S}'\n",
              ('pytest', '-q', '-o', 'markers=docker\n{S}'), ('{S}',), '-o'),
    ShellCase('a lane registered on the command line',
              'pytest -o markers=docker\n',
              ('pytest', '-o', 'markers=docker'), (), '-o'),
)
CONFIG_CASES: tuple[ConfigCase, ...] = (
    ConfigCase('a bare name after another entry (pyproject)', 'pyproject.toml',
               '[tool.pytest.ini_options]\nmarkers = [\n    "docker: needs docker",\n    "{F}",\n]\n',
               ('{F}',)),
    ConfigCase('a bare name first (pyproject)', 'pyproject.toml',
               '[tool.pytest.ini_options]\nmarkers = [\n    "{S}",\n    "docker: needs docker",\n]\n',
               ('{S}',)),
    ConfigCase('a name with a description in the middle (pyproject)', 'pyproject.toml',
               '[tool.pytest.ini_options]\nmarkers = [\n    "docker",\n    "{S}: the quick tier",\n    "nightly",\n]\n',
               ('{S}',)),
    ConfigCase('a multi-line string value (pyproject)', 'pyproject.toml',
               '[tool.pytest.ini_options]\nmarkers = """\ndocker: x\n{F}\n"""\n',
               ('{F}',)),
    ConfigCase('lanes only (pyproject)', 'pyproject.toml',
               '[tool.pytest.ini_options]\nmarkers = [\n    "docker: needs docker",\n    "browser",\n    "nightly",\n]\n',
               ()),
    ConfigCase('a retired name outside markers (pyproject)', 'pyproject.toml',
               '[project]\nname = "x"\nkeywords = ["{F}"]\n[tool.pytest.ini_options]\nmarkers = ["docker"]\n',
               ()),
    ConfigCase('an ini list (pytest.ini)', 'pytest.ini',
               '[pytest]\nmarkers =\n    docker\n    {F}: the final-sha tier\n',
               ('{F}',)),
    ConfigCase('a signature entry (tox.ini)', 'tox.ini',
               '[pytest]\nmarkers =\n    docker\n    {S}(level): parametrised\n',
               ('{S}',)),
    ConfigCase('an entry in setup.cfg', 'setup.cfg',
               '[tool:pytest]\nmarkers =\n    docker\n    {F}\n    nightly\n',
               ('{F}',)),
    ConfigCase('a conftest registration', 'conftest.py',
               'def pytest_configure(config):\n    config.addinivalue_line("markers", "{S}: tier")\n',
               ('{S}',)),
    ConfigCase('a conftest registration of adjacent literals', 'conftest.py',
               'def pytest_configure(config):\n    config.addinivalue_line("markers", "{FA}" "{ST}: tier")\n',
               ('{F}',)),
    ConfigCase('lanes registered by a conftest', 'conftest.py',
               'def pytest_configure(config):\n    config.addinivalue_line("markers", "docker: lane")\n',
               ()),
)
