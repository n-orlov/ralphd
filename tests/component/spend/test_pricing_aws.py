"""Built-in AWS Bedrock rate table (task 009, #14).

Task 052 (#10) let an operator hand-write rates; task 049 stopped an
implausible `$0` from being reported as money. Neither gives a real number for
the route this project actually runs on -- an AIGW-style gateway that bills
Bedrock list price and quotes zero -- unless somebody maintains a private rate
table by hand, which nobody does. So the rates ship *with* ralphd.

What is under test here is the table as DATA plus its wiring discipline:

* it resolves through `PricingMap` (one resolver, not two);
* every documented gateway spelling resolves to a rate;
* region prefixes keep their own -- higher -- rate instead of collapsing onto
  us-east, because this project's own route is `eu.` and 10% of a $25 run is
  not a rounding error;
* an id the table does not know resolves to *nothing* (unavailable beats a
  guess);
* the mirror carries a machine-readable as-of date and a staleness signal, and
  a missing/unparseable date is a hard error rather than a shrug;
* the generated region really is generated: `tools/refresh_bedrock_rates.py`
  reproduces it from pi-ai's bundled provider data.

Nothing here decides *when* the table is consulted (`price_strategy`, task 010)
or how a derived cost is published (task 011).
"""

from __future__ import annotations

import ast
import datetime as dt
import importlib.util
import inspect
import json
import os
import re
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from ralphd.engine import pricing_aws as aws
from ralphd.engine.pricing import PricingMap
from tests.docker_boundary import frozen_datetime_module


REPO = Path(__file__).resolve().parent.parent.parent.parent
TOOL = REPO / "tools" / "refresh_bedrock_rates.py"

# The verbatim usage block of iteration 1 of the run that motivated #14:
# 505628 tokens, quoted cost 0 (see artifacts/reports/pricing-anomaly.md).
RUN_USAGE = {"input": 32, "output": 18320, "cacheRead": 438945, "cacheWrite": 48331}
RUN_MODEL = "amazon-bedrock/eu.anthropic.claude-opus-5"


def _tool():
    """Import the refresh script by path: it is a tool, not an installed module."""
    spec = importlib.util.spec_from_file_location("refresh_bedrock_rates", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --------------------------------------------------------------------------
# every documented gateway form resolves to a rate
# --------------------------------------------------------------------------

# (model id as pi/the gateway reports it, expected input rate USD/Mtok)
GATEWAY_FORMS = [
    # this run's own route, exactly as `iterations/*/meta.json` records it
    ("amazon-bedrock/eu.anthropic.claude-opus-5", 5.5),
    ("amazon-bedrock/us.anthropic.claude-sonnet-5", 2.2),
    ("amazon-bedrock/amazon.nova-pro-v1:0", 0.8),
    # the AIGW spellings from the pricing-anomaly report: same model, two
    # provider prefixes, one price
    ("aigw-openai/openai.gpt-5.6-sol", 4.4),
    ("bedrock-mantle/openai.gpt-5.6-sol", 4.4),
    # bare region-prefixed Bedrock ids (no provider segment at all)
    ("eu.anthropic.claude-sonnet-5", 2.2),
    ("us.anthropic.claude-opus-5", 5.5),
    ("global.anthropic.claude-opus-5", 5.0),
    ("jp.anthropic.claude-sonnet-5", 2.2),
    ("au.anthropic.claude-opus-4-6-v1", 5.5),
    # the slash spelling docs/api.md uses for alias targets
    ("anthropic/claude-sonnet-5", 2.0),
    ("openai/gpt-5.6-sol", 4.4),
    ("amazon-bedrock/anthropic/claude-sonnet-5", 2.0),
    # the 25 Sep 2026 hat lineup: Opus 5.5 (generated) and the gpt-6 family
    # (astra generated; sol and luna from GATEWAY_RATES)
    ("amazon-bedrock/eu.anthropic.claude-opus-5-5", 4.4),
    ("global.anthropic.claude-opus-5-5", 4.0),
    ("aigw-openai/openai.gpt-6-astra", 11.0),
    ("aigw-openai/openai.gpt-6-sol", 2.2),
    ("aigw-openai/openai.gpt-6-luna", 0.11),
    ("bedrock-mantle/openai.gpt-6-sol", 2.2),
]


@pytest.mark.parametrize(("model", "input_rate"), GATEWAY_FORMS)
def test_every_documented_gateway_form_resolves_to_a_rate(model, input_rate):
    rate = aws.rate_for(model)
    assert rate is not None, f"{model} resolves to no rate"
    assert rate.input == pytest.approx(input_rate)
    assert rate.output > rate.input  # sanity: output is never cheaper


def test_every_provider_prefix_is_aliased_away_mechanically():
    """A new gateway provider is a tuple entry, not a new code path."""
    for provider in aws.PROVIDER_PREFIXES:
        rate = aws.rate_for(f"{provider}/eu.anthropic.claude-opus-5")
        assert rate is not None and rate.input == pytest.approx(5.5), provider


def test_the_run_that_motivated_the_issue_now_derives_real_money():
    """The zero-quote iteration of THIS project's run becomes a number.

    Not an assertion about the exact bill -- an assertion that the table plus
    the existing `derive()` arithmetic turn a 505k-token iteration from
    `unknown` into ~$1, i.e. ~$25 over a run of this size.
    """
    derived = aws.pricing_map().derive(RUN_USAGE, RUN_MODEL)
    assert derived is not None
    assert 0.5 < derived < 3.0, derived
    # every counter contributes at its own rate, cacheRead included
    expected = (
        32 * 5.5 + 18320 * 27.5 + 438945 * 0.55 + 48331 * 6.875
    ) / 1_000_000
    assert derived == pytest.approx(round(expected, 6))


def test_a_hand_computed_bill_matches_the_refreshed_gpt_5_6_sol_rate():
    """Task 020's pi-ai 0.85.1 refresh moved `openai.gpt-5.6-sol`'s input rate
    from 5.5 to 4.4 USD/Mtok (output 22.0, cacheRead 0.44, cacheWrite 5.5, all
    read off the shipped table itself below -- this pins the refreshed number,
    not the pre-refresh one).

    Hand computation for 1,000,000 input + 500,000 output + 200,000 cacheRead
    + 100,000 cacheWrite tokens, at $/Mtok input=4.4 output=22.0 cacheRead=0.44
    cacheWrite=5.5:

        input:      1,000,000 * 4.4  / 1_000_000 = 4.4
        output:       500,000 * 22.0 / 1_000_000 = 11.0
        cacheRead:    200,000 * 0.44 / 1_000_000 = 0.088
        cacheWrite:   100,000 * 5.5  / 1_000_000 = 0.55
        total = 4.4 + 11.0 + 0.088 + 0.55 = 16.038
    """
    rate = aws.rate_for("openai.gpt-5.6-sol")
    assert rate is not None
    assert (rate.input, rate.output, rate.cache_read, rate.cache_write) == (
        4.4, 22.0, 0.44, 5.5,
    )
    usage = {"input": 1_000_000, "output": 500_000,
             "cacheRead": 200_000, "cacheWrite": 100_000}
    derived = aws.pricing_map().derive(usage, "openai.gpt-5.6-sol")
    assert derived == pytest.approx(16.038)


# --------------------------------------------------------------------------
# regions are not collapsed, unknown ids are not guessed
# --------------------------------------------------------------------------


def test_region_prefixes_keep_their_own_rate():
    """A regional endpoint is ~10% above `global.`. Collapsing lies."""
    eu = aws.rate_for("eu.anthropic.claude-opus-5")
    glob = aws.rate_for("global.anthropic.claude-opus-5")
    assert eu.input > glob.input
    assert eu.input == pytest.approx(glob.input * 1.1)
    assert eu.output == pytest.approx(27.5)
    assert aws.rate_for("global.anthropic.claude-opus-5-5").input < \
        aws.rate_for("eu.anthropic.claude-opus-5-5").input


@pytest.mark.parametrize("model", [
    "aigw-openai/openai.gpt-9-does-not-exist",
    "amazon-bedrock/eu.anthropic.claude-opus-99",
    "anthropic/claude-opus-5",            # no region-less entry exists upstream
    "ollama/llama3",
    "my-gateway/big-model",
    "",
    None,
])
def test_an_unknown_id_resolves_to_nothing_rather_than_a_neighbour(model):
    assert aws.rate_for(model) is None


def test_the_table_never_prices_a_cache_counter_at_zero():
    """A `0` cache rate in the mirror is dropped, so it falls back to `input`."""
    for model, entry in aws.RATES.items():
        assert entry.get("cacheRead") != 0, model
        assert entry.get("cacheWrite") != 0, model
        assert entry.get("input", 0) > 0, model
        assert entry.get("output", 0) > 0, model
    # dropped, not stored: nova has no cacheWrite tier, so writes cost input
    rate = aws.rate_for("amazon.nova-pro-v1:0")
    assert rate.per_mtok("cacheWrite") == pytest.approx(rate.input)
    assert rate.per_mtok("cacheRead") == pytest.approx(0.2)


def test_gateway_rates_sit_outside_the_generated_region_and_yield_to_it(monkeypatch):
    """Hand-kept ids never enter the generated table, and a refresh that
    starts listing one takes over its rate."""
    tool = _tool()
    shipped = tool.generated_region(Path(inspect.getfile(aws)).read_text())
    for model in aws.GATEWAY_RATES:
        assert f'"{model}"' not in shipped, model
        assert model not in aws.RATES, model
    monkeypatch.setitem(aws.RATES, "openai.gpt-6-sol",
                        {"input": 9.0, "output": 90.0})
    aws.pricing_map.cache_clear()
    try:
        assert aws.rate_for("aigw-openai/openai.gpt-6-sol").input == pytest.approx(9.0)
    finally:
        monkeypatch.undo()
        aws.pricing_map.cache_clear()
    assert aws.rate_for("aigw-openai/openai.gpt-6-sol").input == pytest.approx(2.2)


def test_table_keys_are_bedrock_ids_not_gateway_ids():
    """Keys carry no provider segment: that is what `ALIASES` is for."""
    for model in aws.RATES:
        assert "/" not in model, model
        assert "." in model, model
    assert len(aws.RATES) > 50


# --------------------------------------------------------------------------
# one resolver, not two
# --------------------------------------------------------------------------


def test_the_table_is_exposed_as_a_pricing_map():
    built = aws.pricing_map()
    assert isinstance(built, PricingMap)
    assert built is aws.pricing_map()  # built once, treated read-only
    assert built.models and built.aliases
    assert not built.free  # "free" is an operator declaration, never built in


def test_the_module_defines_no_second_resolver():
    """Matching rules live in `pricing.py`; this module is data plus wiring."""
    src = inspect.getsource(aws)
    for smell in ("def _match", "def canonical", "fnmatch", "re.match", "startswith("):
        assert smell not in src, f"pricing_aws.py should not implement matching: {smell}"
    assert "from .pricing import PricingMap" in src


def test_pricing_map_applies_the_documented_matching_rules():
    """Longest alias pattern wins, one hop, single trailing `*` -- as documented."""
    built = aws.pricing_map()
    # longest pattern first: the vendor-qualified alias beats the bare strip
    assert built.canonical("amazon-bedrock/anthropic/claude-sonnet-5") == "anthropic.claude-sonnet-5"
    assert built.canonical("amazon-bedrock/eu.anthropic.claude-opus-5") == "eu.anthropic.claude-opus-5"
    # one hop only: an id with no alias is returned unchanged
    assert built.canonical("eu.anthropic.claude-opus-5") == "eu.anthropic.claude-opus-5"


# --------------------------------------------------------------------------
# as-of date and staleness signal
# --------------------------------------------------------------------------


def _as_of_date_checks(today: dt.date) -> None:
    assert aws.AS_OF, "pricing_aws.AS_OF must be set"
    assert aws.as_of_date() == dt.date.fromisoformat(aws.AS_OF)
    assert aws.as_of_date().isoformat() == aws.AS_OF, "the as-of date is written as ISO-8601"
    # never after the injected "today" (the spend conftest's PRICING_TODAY), so the check reads
    # neither the host clock nor the checkout's file dates
    assert aws.as_of_date() <= today
    assert aws.age_days() == (today - aws.as_of_date()).days >= 0
    assert aws.STALE_AFTER_DAYS > 0


# What reads the host's date or a file's dates, by name. The `time` module's clock readers, the
# `datetime` constructors that read the clock, and the `os` file-metadata readers.
_TIME_READERS = {"time", "time_ns", "strftime", "localtime", "gmtime", "ctime", "asctime", "mktime",
                 "clock_gettime", "clock_gettime_ns"}
_DATE_READERS = {"now", "today", "utcnow", "fromtimestamp", "utcfromtimestamp"}
_FILE_READERS = {"stat", "lstat", "fstat", "getmtime", "getctime", "getatime"}
_AMBIENT_NAMES = (_TIME_READERS - {"time"}) | _DATE_READERS | (_FILE_READERS - {"stat"})
_AMBIENT_ATTRS = {"st_mtime", "st_ctime", "st_atime", "st_mtime_ns", "st_ctime_ns", "st_atime_ns"}
_CLOCK_MODULES = {"time"}


def _reads_host_date(fn) -> str | None:
    """Why calling the C function `fn` reads the host's date or a file's dates, else None:
    whatever name or import it was reached by, the function object is the same."""
    name = getattr(fn, "__name__", "")
    owner = getattr(fn, "__self__", None)
    if getattr(fn, "__module__", None) == "time" and name in _TIME_READERS:
        return f"time.{name}"
    if isinstance(owner, type) and issubclass(owner, dt.date) and name in _DATE_READERS:
        return f"{owner.__name__}.{name}"
    if name in _FILE_READERS and (getattr(fn, "__module__", None) in ("posix", "nt", "os")
                                   or type(owner).__name__ == "DirEntry"):
        return f"os.{name}"
    return None


@contextmanager
def _no_host_dates():
    """Run the body with every C-level call watched (`sys.setprofile`), and fail if it read the
    host clock or a file's dates: a reader reached through an alias, a `from time import`, a
    `getattr` or a helper is still the same function object."""
    seen: list[str] = []

    def watch(_frame, event, arg):
        if event == "c_call" and (why := _reads_host_date(arg)):
            seen.append(why)

    before = sys.getprofile()
    sys.setprofile(watch)
    try:
        yield seen
    finally:
        sys.setprofile(before)
    assert not seen, f"a pricing date check read the host clock or file dates: {seen}"


def _ambient_date_reads(source: str) -> list[str]:
    """Every spelling, in `source`, that reaches a host-date or file-date reader: an attribute
    (called or not), a bare name called, an import from the clock module, an import of a reader
    by name, and a `getattr` naming one."""
    found = []
    for node in ast.walk(ast.parse(source)):
        hit = (
            (isinstance(node, ast.Attribute)
             and node.attr in _AMBIENT_NAMES | _AMBIENT_ATTRS | {"time", "time_ns"}
             and not (node.attr == "time" and not isinstance(node.ctx, ast.Load)))
            or (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in _AMBIENT_NAMES)
            or (isinstance(node, ast.Import)
                and any(a.name.split(".")[0] in _CLOCK_MODULES for a in node.names))
            or (isinstance(node, ast.ImportFrom)
                and ((node.module or "").split(".")[0] in _CLOCK_MODULES
                     or any(a.name in _AMBIENT_NAMES for a in node.names)))
            or (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in ("getattr", "__import__", "import_module")
                and any(isinstance(a, ast.Constant) and a.value in
                        _AMBIENT_NAMES | _AMBIENT_ATTRS | _CLOCK_MODULES | {"time"}
                        for a in node.args))
            or (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "import_module"
                and any(isinstance(a, ast.Constant) and a.value in _CLOCK_MODULES
                        for a in node.args))
        )
        if hit:
            found.append(f"{getattr(node, 'lineno', '?')}: {ast.unparse(node)}")
    return found


# A child process is a host-date read in disguise: `date -u +%F`, `python -c ...`, a shell line
# hand the check a "today" that is the host's, and no in-process watch sees the clock it read.
# So nothing in this module starts a process at all, and nothing here may spell a host-clock
# command, whatever the test's own date input looks like.
_CHILD_EVENTS = {"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn",
                 "os.fork", "os.forkpty", "pty.spawn"}
_CLOCK_COMMANDS = {"date", "hwclock", "timedatectl", "rdate", "ntpdate", "sntp", "uptime"}
_WRAPPERS = {"env", "nice", "time", "timeout", "sudo", "command", "exec", "nohup", "busybox"}
_CHILD_WATCH: list[list[str]] = []


def _child_audit(event: str, args) -> None:
    if _CHILD_WATCH and event in _CHILD_EVENTS:
        _CHILD_WATCH[-1].append(event)
        raise AssertionError(f"a pricing test started a child process ({event} {args[:2]!r}): a "
                             "child's host date is not an injected date")


sys.addaudithook(_child_audit)


@contextmanager
def _watch_child_processes():
    """Refuse (and record) every process start in the body, before it happens."""
    seen: list[str] = []
    _CHILD_WATCH.append(seen)
    try:
        yield seen
    finally:
        _CHILD_WATCH.pop()


@contextmanager
def _no_child_process():
    with _watch_child_processes() as seen:
        yield seen
    assert not seen, f"a pricing test started a child process, even if it swallowed the refusal: {seen}"


@pytest.fixture(autouse=True)
def _pricing_tests_start_no_process():
    with _no_child_process():
        yield


def _child_clock_reads(source: str) -> list[str]:
    """Every spelling, in `source`, of a command that prints the host's date or time: a command
    line string (`/usr/bin/date -u +%F`, `sh -c "date"`), or an argv list naming one (first, after
    a wrapper such as `env`, or by a path)."""
    def is_clock(word: str) -> bool:
        return os.path.basename(word) in _CLOCK_COMMANDS

    tree = ast.parse(source)
    docs = {id(n.body[0].value) for n in ast.walk(tree)
            if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and n.body and isinstance(n.body[0], ast.Expr)}         # prose, not a command
    found = []
    for node in ast.walk(tree):
        hit = False
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
            words = re.split(r"[\s;&|()<>'\"`$]+", node.value.strip())
            hit = any(is_clock(w) and (w == words[0] or os.sep in w or words[words.index(w) - 1] in _WRAPPERS)
                      and (len(words) > 1 or os.sep in w) for w in words if w)
        elif isinstance(node, (ast.List, ast.Tuple)):
            items = [e.value if isinstance(e, ast.Constant) and isinstance(e.value, str) else None
                     for e in node.elts]
            hit = any(w and is_clock(w) and (i == 0 or os.sep in w or items[i - 1] in _WRAPPERS)
                      for i, w in enumerate(items))
        if hit:
            found.append(f"{getattr(node, 'lineno', '?')}: {ast.unparse(node)}")
    return found


def test_the_table_carries_a_machine_readable_as_of_date(pricing_today, monkeypatch):
    """A rate table with no as-of date is a future lie. The checks run on injected dates alone:
    the age is the injected "today" minus the as-of date, at two more injected days besides the
    area's own (the host's date can equal at most one, so a host-clock read gives another number
    for at least one); every check runs with every C-level clock and file-date reader watched, so
    a check that reads the host's date or the table file's mtime -- by any name or import -- fails;
    and no spend test, nor the boundary they share, spells such a read in its source."""
    with _no_host_dates():
        _as_of_date_checks(pricing_today)
    for other in (aws.as_of_date(), aws.as_of_date() + dt.timedelta(days=aws.STALE_AFTER_DAYS)):
        with monkeypatch.context() as mp:
            mp.setattr(aws, "dt", frozen_datetime_module(dt, other))
            with _no_host_dates():
                _as_of_date_checks(other)
                assert aws.staleness()["stale"] is False and aws.staleness()["ageDays"] == (
                    other - aws.as_of_date()).days

    def forbidden(*_a, **_kw):
        raise AssertionError("a pricing date check read checkout metadata")

    with monkeypatch.context() as mp:
        mp.setattr(Path, "stat", forbidden)
        _as_of_date_checks(pricing_today)
        with pytest.raises(AssertionError, match="checkout metadata"):
            Path(aws.__file__).stat()

    # the watch sees a reader however it is reached (written as text, so the source scan below
    # does not count these deliberate reads as the spend tests' own)
    reach = {
        "from-import": "from time import strftime as c; dt.date.fromisoformat(c('%Y-%m-%d'))",
        "getattr": "getattr(dt.datetime, 'now')(dt.UTC)",
        "bound alias": "f = dt.date.today; f()",
        "helper": "os.path.getmtime(aws.__file__)",
        "file date": "dt.date.fromtimestamp(os.stat(aws.__file__).st_mtime)",
        "time module": "__import__('time').localtime()",
    }
    for read in reach.values():
        with pytest.raises(AssertionError, match="host clock or file dates"):
            with _no_host_dates():
                exec(read, {"dt": dt, "os": os, "aws": aws})

    # ... and a child process's date is a host date too: the module starts no process, so the
    # parsed output of a host date command never stands in for the injected date, wherever in
    # the test it is read (the refusal comes before the child starts, so nothing runs here)
    date_cmd = "da" + "te"         # not spelt whole: the source scan below reads this file too
    children = {
        "argv": lambda: subprocess.run([f"/usr/bin/{date_cmd}", "-u", "+%F"], capture_output=True),
        "bare argv": lambda: subprocess.check_output([date_cmd, "+%F"]),
        "shell line": lambda: subprocess.run(f"{date_cmd} -u +%F", shell=True),
        "os.system": lambda: os.system(f"{date_cmd} +%F"),
        "interpreter": lambda: subprocess.run([sys.executable, "-c", "print(1)"]),
    }
    for name, child in children.items():
        with _watch_child_processes() as started:
            with pytest.raises(AssertionError, match="child's host date"):
                child()
        assert len(started) == 1, f"{name}: the refused start is recorded"
    with pytest.raises(AssertionError, match="child process"):
        with _no_child_process():          # a swallowed refusal still fails the test
            try:
                subprocess.run([date_cmd, "+%F"])
            except AssertionError:
                pass

    spend = Path(__file__).parent
    shared = [*sorted(spend.rglob("*.py")), REPO / "tests" / "docker_boundary.py"]
    reads = {str(f.relative_to(REPO)): r for f in shared
             if (r := _ambient_date_reads(f.read_text()) + _child_clock_reads(f.read_text()))}
    assert reads == {}, f"spend tests read the host clock or file dates: {reads}"
    for spelling in (
        f"today = dt.date.fromisoformat(subprocess.check_output(['/usr/bin/{date_cmd}', '-u', '+%F'], text=True).strip())",
        f"subprocess.run('{date_cmd} -u +%F', shell=True)",
        f"os.system('/bin/{date_cmd} +%F')",
        f"subprocess.run(['sh', '-c', '{date_cmd} +%F'])",
        f"subprocess.run(['env', '{date_cmd}', '+%F'])",
        f"subprocess.run(['{date_cmd}', '-u'])",
        f"cmd = ('/usr/bin/{date_cmd}', '+%s')",
    ):
        assert _child_clock_reads(spelling), spelling
    for innocent in ("assert row['date'] == 'x'", "d = {'date': 1}", "['name', 'date']", "x = 'update the date'",
                     "subprocess.run(['ralphctl', 'status'])"):
        assert not _child_clock_reads(innocent), innocent
    for spelling in (
        "assert d <= dt.datetime.now(dt.UTC).date()",
        "age = time.time() - os.path.getmtime(p)",
        "t = Path(p).stat().st_mtime",
        "x = dt.date.today()",
        "from time import strftime\nd = dt.date.fromisoformat(strftime('%Y-%m-%d'))",
        "d = dt.date.fromisoformat(strftime('%Y-%m-%d'))",
        "from datetime import date\nf = date.today\nd = f()",
        "d = getattr(dt.date, 'today')()",
        "import time as t\nd = t.localtime()",
        "from os.path import getmtime",
        "clock = importlib.import_module('time')",
    ):
        assert _ambient_date_reads(spelling), spelling


@pytest.mark.parametrize("bad", ["", "   ", "not-a-date", "2026-13-40", "today"])
def test_a_missing_or_unparseable_as_of_date_is_an_error(monkeypatch, bad):
    monkeypatch.setattr(aws, "AS_OF", bad)
    with pytest.raises(ValueError):
        aws.as_of_date()
    # ... and shows up as data, not a crash, on the reporting surface
    signal = aws.staleness()
    assert signal["asOfValid"] is False
    assert signal["stale"] is True          # unknown age is not fresh
    assert signal["ageDays"] is None
    assert aws.age_days() is None
    assert aws.is_stale() is True


def test_the_staleness_signal_flips_at_the_documented_threshold():
    as_of = aws.as_of_date()
    fresh = as_of + dt.timedelta(days=aws.STALE_AFTER_DAYS)
    stale = as_of + dt.timedelta(days=aws.STALE_AFTER_DAYS + 1)
    assert aws.age_days(fresh) == aws.STALE_AFTER_DAYS
    assert aws.is_stale(fresh) is False
    assert aws.is_stale(stale) is True
    assert aws.staleness(stale)["stale"] is True
    assert aws.staleness(fresh)["stale"] is False


def test_the_staleness_signal_names_its_provenance_and_refresh_path():
    signal = aws.staleness()
    assert signal["table"] == aws.TABLE_NAME == "builtin-aws-bedrock"
    assert signal["models"] == len(aws.RATES)
    assert "pi-ai" in signal["source"]
    assert signal["sourceUrl"].startswith("https://aws.amazon.com/bedrock/pricing")
    assert "@earendil-works/pi-ai@" in signal["sourceVersion"]
    # the refresh command is a real, runnable path in this repo
    script = signal["refresh"].split()[-1]
    assert (REPO / script).is_file(), signal["refresh"]
    described = aws.describe()
    assert described["table"] == aws.TABLE_NAME
    assert described["aliases"] == len(aws.ALIASES)
    assert json.dumps(described)  # JSON-serialisable: it goes into GET /config


def test_a_stale_table_warns_when_the_map_is_built(monkeypatch, caplog):
    monkeypatch.setattr(aws, "AS_OF", "2000-01-01")
    aws.pricing_map.cache_clear()
    try:
        with caplog.at_level("WARNING", logger="ralphd.pricing"):
            aws.pricing_map()
        assert any("stale" in r.getMessage() for r in caplog.records)
    finally:
        aws.pricing_map.cache_clear()


# --------------------------------------------------------------------------
# the generated region really is generated
# --------------------------------------------------------------------------


def test_the_rate_table_is_a_marked_generated_region():
    src = Path(inspect.getfile(aws)).read_text()
    assert src.count("# BEGIN GENERATED RATES") == 1
    assert src.count("# END GENERATED RATES") == 1
    tool = _tool()
    region = tool.generated_region(src)
    assert region, "generated region is empty"
    assert all(len(line) <= 100 for line in region)  # ruff line-length
    assert "do not hand-edit" in src.lower()


def test_the_refresh_tool_reproduces_the_shipped_table():
    """The documented refresh path, run against the exact mirror recorded in
    SOURCE_VERSION, is the one that produced what ships.

    Pinned to a checked-in copy of that pi-ai release's bundled provider data
    (`tests/data/amazon-bedrock-<version>.json`) rather than whatever pi-ai
    happens to be installed locally via `find_source()`'s autodetection: the
    sandbox's local pi-ai install and the mirror a refresh actually used are
    two different things (task 020 refreshed from an npm-packed pi-ai 0.85.1
    while this container's own pi-ai install stayed at 0.84.1), so coupling
    this assertion to whatever the ambient environment happens to have
    installed made it pass or fail on an accident of the sandbox image rather
    than on whether the shipped table is genuinely what the tool produces
    from its documented source.
    """
    tool = _tool()
    version_tag = aws.SOURCE_VERSION.rsplit("@", 1)[-1]
    fixture = REPO / "tests" / "data" / f"amazon-bedrock-{version_tag}.json"
    assert fixture.is_file(), f"no checked-in mirror for {aws.SOURCE_VERSION}: {fixture}"
    models = json.loads(fixture.read_text())[tool.API_KEY]
    rendered = tool.render_rates(models)
    shipped = tool.generated_region(Path(inspect.getfile(aws)).read_text())
    assert rendered == shipped, (
        "the shipped rate table no longer matches its source; "
        f"rerun {aws.REFRESH_CMD}"
    )


def test_the_check_guard_fails_against_a_deliberately_stale_table(tmp_path, monkeypatch):
    """The documented `--check` path is a GUARD, not an inspection: it must
    fail loudly on real drift, never skip.

    Task 021 (F.2). `test_the_refresh_tool_reproduces_the_shipped_table`
    above only proves `main(["--check"])` passes on the table this repo
    actually ships (the happy path); this node proves the other direction --
    that the same guard, run against a shipped file whose generated region
    has been deliberately mutated to disagree with its own mirror, exits
    non-zero rather than exiting 0 or being skipped for lack of an
    environment probe. `tool.TARGET` is monkeypatched to a throwaway file
    (never the real `pricing_aws.py`) so nothing in the live tree is
    touched.
    """
    tool = _tool()
    version_tag = aws.SOURCE_VERSION.rsplit("@", 1)[-1]
    fixture = REPO / "tests" / "data" / f"amazon-bedrock-{version_tag}.json"
    real = Path(inspect.getfile(aws)).read_text()
    stale = real.replace('"input": 4.4', '"input": 999.0', 1)
    assert stale != real, "the substring this test stales is no longer present"
    staged = tmp_path / "pricing_aws.py"
    staged.write_text(stale)
    monkeypatch.setattr(tool, "TARGET", staged)

    rc = tool.main(["--check", str(fixture)])

    assert rc == 1, "the guard must fail (non-zero exit), not pass or skip, on a stale table"


def test_the_check_guard_passes_with_no_positional_source_against_the_shipped_table(monkeypatch):
    """PRD F, Definition of done predicate 6: a source-less `--check` must
    exit 0 against the table this repo actually ships, in ANY sandbox --
    including one whose ambient pi-ai install disagrees with the version the
    shipped table was generated from (this project's own dev image ships
    pi-ai 0.84.1 while the shipped table is generated from 0.85.1).

    A source-less `--check` must validate against the checked-in fixture for
    the table's own recorded `SOURCE_VERSION`
    (`find_check_source()`), never against whatever `find_source()`'s ambient
    autodetection happens to turn up: `find_source` is monkeypatched here to
    raise, so a pass proves the fixture path actually ran rather than having
    gotten lucky because this sandbox's ambient install happened to agree.
    """
    tool = _tool()

    def _must_not_run():
        raise AssertionError(
            "find_source() (ambient autodetection) must not run for a source-less --check"
        )

    monkeypatch.setattr(tool, "find_source", _must_not_run)

    rc = tool.main(["--check"])

    assert rc == 0, "the shipped table must validate against its own recorded SOURCE_VERSION fixture"


def test_the_refresh_tool_drops_zero_cache_rates_and_wraps_long_lines():
    tool = _tool()
    lines = tool.render_rates({
        "vendor.no-cache-tier": {"cost": {"input": 1.0, "output": 2.0, "cacheWrite": 0}},
        "vendor.a-model-id-so-long-that-the-rendered-entry-cannot-fit-on-one-line-at-all":
            {"cost": {"input": 12.5, "output": 62.5, "cacheRead": 1.25, "cacheWrite": 15.625}},
        "vendor.unpriced": {"cost": {}},
    })
    body = "\n".join(lines)
    assert '"vendor.no-cache-tier": {"input": 1.0, "output": 2.0},' in body
    assert "cacheWrite" not in body.split("vendor.a-model")[0]
    assert "vendor.unpriced" not in body          # nothing to price with -> skipped
    assert all(len(line) <= 100 for line in lines)
    assert any(line.endswith(":") for line in lines)  # long entry wrapped


def test_the_refresh_tool_rewrites_only_the_generated_region(tmp_path):
    tool = _tool()
    original = Path(inspect.getfile(aws)).read_text()
    updated = tool.rewrite(original, ['    "vendor.only": {"input": 1.0, "output": 2.0},'],
                           "2099-01-02", "@earendil-works/pi-ai@9.9.9")
    assert 'AS_OF = "2099-01-02"' in updated
    assert 'SOURCE_VERSION = "@earendil-works/pi-ai@9.9.9"' in updated
    assert tool.generated_region(updated) == ['    "vendor.only": {"input": 1.0, "output": 2.0},']
    # everything outside the region survives verbatim
    for keep in ("def as_of_date", "PROVIDER_PREFIXES", "STALE_AFTER_DAYS", "def staleness"):
        assert keep in updated
    assert original.count("AS_OF = ") == updated.count("AS_OF = ") == 1


def test_the_refresh_path_is_documented_for_an_operator():
    cli_doc = (REPO / "docs" / "cli.md").read_text()
    assert "tools/refresh_bedrock_rates.py" in cli_doc
    assert "as-of" in cli_doc.lower()
    assert "builtin-aws-bedrock" in cli_doc
    # the doc points at the constant rather than repeating the date, so a
    # refresh cannot rot the prose
    assert aws.AS_OF not in cli_doc
