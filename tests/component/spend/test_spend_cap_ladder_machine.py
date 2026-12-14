"""The spend cap ladder as a stateful property test (E.5).

A run's caps (`resolve`, then `apply_budget_specs` for each `ralphctl budget`) are held against
its counters (a hat's, a provider's and the run total's, for the run and for the current
approach). The ladder decides which cap is reported first (`spent_cap`: the overall level before
the per-approach one, and within a level the hat, then the provider of the model about to run,
then `total`), which caps a resume still names (`spent_caps`), and which caps have reached 80 %
(`warnings_reached`, deduplicated by `warning_key`). The hand-enumerated cases that used to pin
this one transition at a time (the fixed reporting order over six spent caps, a raised cap that
warns again, a per-approach cap that warns in each approach, a top-up that lifts a spent cap) are
rules of one `RuleBasedStateMachine` here: Hypothesis chooses their order and their arguments, and
the model below is the specification each step is checked against.

The seed is pinned: every run derives its examples from the test's own source
(`derandomize=True`, no example database), so a CI run replays what a laptop run saw. A
counterexample that shrinks out of a rule is saved as an explicit `@example` on a property test
or as a named case of `LEGAL_SEQUENCES`, never only as a database entry. The machine found no
counterexample; `LEGAL_SEQUENCES` replays the checkpoints the replaced tests named.

Amounts are multiples of 0.25, so a counter reaching a cap is an exact float comparison and
the model needs no tolerance.

The plant tests prove the machine bites: a ladder with one wrong rung planted in (`total` ahead
of the hat, a warning at 90 %, a top-up that sets instead of adds) makes it fail.
"""

from __future__ import annotations

import copy
from fractions import Fraction

import pytest
from hypothesis import HealthCheck, Phase, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    rule,
    run_state_machine_as_test,
)

from ralphd.engine import spend_caps

# One pinned configuration for every Hypothesis test of this module: `derandomize` fixes the seed
# (it is derived from the test's own source, the same on every host), `database=None` keeps a
# counterexample out of a per-host directory.
PINNED = settings(
    derandomize=True,
    database=None,
    deadline=None,
    max_examples=120,
    stateful_step_count=18,
    print_blob=True,
    suppress_health_check=[HealthCheck.too_slow],
)

PROVIDER = "aigw-openai"
OTHER_PROVIDER = "anthropic"
HATS = ("planning", "worker", "review")
KEYS = (*HATS, PROVIDER, OTHER_PROVIDER, spend_caps.TOTAL)
LEVELS = spend_caps.LEVELS
# (hat about to run, provider of the model about to run): the provider is None for a hat with no model
RUNS = [(hat, provider) for hat in HATS for provider in (None, PROVIDER, OTHER_PROVIDER)]

_USD = st.sampled_from([1.0, 2.0, 4.0, 5.0])
_COST = st.sampled_from([0.25, 0.5, 1.0, 2.0])
_LEVEL = st.sampled_from(LEVELS)
_KEY = st.sampled_from(KEYS)
_RUN = st.sampled_from(RUNS)


def _expected_order(hat: str, provider: str | None) -> list[str]:
    """The keys a dispatch of `hat` on `provider` is held against, in the order they are reported."""
    return list(dict.fromkeys([hat, *([provider] if provider else []), spend_caps.TOTAL]))


class SpendCapLadder(RuleBasedStateMachine):
    """Model: `caps` maps `(level, key)` to `(usd, source)`; `counters` maps `(level, key)` to
    the spend a cap on that key is held against (`level` is `overall` or the number of the
    approach); `approach` is the current one; `warned` is the engine's dedup set."""

    def __init__(self):
        super().__init__()
        self.caps: dict = {}
        self.model: dict[tuple[str, str], tuple[float, str]] = {}
        self.overall: dict[str, float] = {}
        self.by_approach: dict[int, dict[str, float]] = {}
        self.provider_overall: dict[str, float] = {}
        self.provider_by_approach: dict[int, dict[str, float]] = {}
        self.approach = 1
        self.warned: dict[str, tuple] = {}

    # -- the spend document the engine keeps, built from the model's counters -----------------

    def spend_doc(self) -> dict:
        return {
            "overall": dict(self.overall),
            "byApproach": {str(n): dict(b) for n, b in self.by_approach.items()},
            "providers": {
                "overall": dict(self.provider_overall),
                "byApproach": {str(n): dict(b) for n, b in self.provider_by_approach.items()}},
        }

    def counter(self, level: str, key: str, provider: str | None) -> float:
        """The counter a cap on `key` at `level` is held against: the provider's own for a
        provider key, the hat's or the run total's for the others."""
        is_provider = key not in HATS and key != spend_caps.TOTAL
        if level == "overall":
            table = self.provider_overall if is_provider else self.overall
        else:
            source = self.provider_by_approach if is_provider else self.by_approach
            table = source.get(self.approach, {})
        return table.get(key, 0.0)

    # -- steps ---------------------------------------------------------------------------------

    @initialize(
        registry=st.dictionaries(_LEVEL, st.dictionaries(_KEY, _USD, max_size=3), max_size=2),
        template=st.dictionaries(_LEVEL, st.dictionaries(_KEY, _USD, max_size=3), max_size=2),
        flags=st.lists(st.tuples(_LEVEL, _KEY, _USD), max_size=4),
    )
    def resolve_the_layers(self, registry, template, flags):
        """The registry, then the template, then the flags: a stronger layer replaces a weaker
        one's entry for the same key at the same level and is recorded with its own source."""
        self.caps = spend_caps.resolve(
            registry, template,
            [f"{key}={usd}" for level, key, usd in flags if level == "overall"],
            [f"{key}={usd}" for level, key, usd in flags if level == "per_approach"])
        for source, block in (("registry", registry), ("template", template)):
            for level, entries in block.items():
                for key, usd in entries.items():
                    self.model[(level, key)] = (usd, source)
        for level, key, usd in flags:
            self.model[(level, key)] = (usd, "flag")

    @rule(run=_RUN, cost=_COST)
    def spend(self, run, cost):
        """An iteration of `hat` on `provider` counts against the hat, the total and the provider,
        for the run and for the current approach."""
        hat, provider = run
        names = [hat, spend_caps.TOTAL]
        for table in (self.overall, self.by_approach.setdefault(self.approach, {})):
            for name in names:
                table[name] = table.get(name, 0.0) + cost
        if provider:
            for table in (self.provider_overall,
                          self.provider_by_approach.setdefault(self.approach, {})):
                table[provider] = table.get(provider, 0.0) + cost

    @rule()
    def a_new_approach_starts_with_fresh_counters(self):
        self.approach += 1

    def _budget(self, level: str, specs: list[tuple[str, str, float | None]]):
        snapshot = copy.deepcopy(self.caps)
        want = {key: value for key, value in self.model.items()}
        refused = False
        for key, kind, usd in specs:
            if kind == spend_caps.BUDGET_REMOVE:
                want.pop((level, key), None)
            elif kind == spend_caps.BUDGET_ADD:
                if (level, key) not in want:
                    refused = True
                    break
                want[(level, key)] = (round(want[(level, key)][0] + usd, 6), "budget")
            else:
                want[(level, key)] = (usd, "budget")
        if refused:
            with pytest.raises(spend_caps.SpendCapError):
                spend_caps.apply_budget_specs(self.caps, {level: specs})
        else:
            applied = spend_caps.apply_budget_specs(self.caps, {level: specs})
            assert self.caps == snapshot, "the caps handed in were modified"
            self.caps, self.model = applied, want
        assert self.caps == snapshot or not refused, "a refused request changed the caps"

    @rule(level=_LEVEL, key=_KEY, usd=_USD)
    def set_a_cap(self, level, key, usd):
        self._budget(level, [(key, spend_caps.BUDGET_SET, usd)])

    @rule(level=_LEVEL, key=_KEY, usd=_USD)
    def top_a_cap_up(self, level, key, usd):
        """A top-up of a key with no cap at that level is refused and changes nothing."""
        self._budget(level, [(key, spend_caps.BUDGET_ADD, usd)])

    @rule(level=_LEVEL, key=_KEY)
    def remove_a_cap(self, level, key):
        self._budget(level, [(key, spend_caps.BUDGET_REMOVE, None)])

    @rule(level=_LEVEL, keys=st.lists(_KEY, min_size=2, max_size=3), usd=_USD)
    def several_specs_in_one_request(self, level, keys, usd):
        self._budget(level, [(keys[0], spend_caps.BUDGET_SET, usd),
                             (keys[1], spend_caps.BUDGET_ADD, usd),
                             *[(k, spend_caps.BUDGET_REMOVE, None) for k in keys[2:]]])

    @rule(run=_RUN)
    def warn_for_a_dispatch(self, run):
        """What the engine does after an iteration: take every cap at 80 % and warn once per
        `warning_key`. A key names the level, the approach (per-approach caps only), the cap key
        and its amount, so it is one-to-one with the model's identity of a warning."""
        hat, provider = run
        for hit in spend_caps.warnings_reached(self.caps, self.spend_doc(), self.approach,
                                               hat, provider):
            identity = (hit.level, self.approach if hit.level == "per_approach" else None,
                        hit.hat, hit.cap)
            warning_key = spend_caps.warning_key(hit, self.approach)
            assert self.warned.setdefault(warning_key, identity) == identity, (
                f"{warning_key!r} stands for two warnings: {self.warned[warning_key]} and "
                f"{identity}")
        assert len(set(self.warned.values())) == len(self.warned)

    # -- the specification each step is checked against ---------------------------------------

    def _expected_hits(self, hat, provider, level=None):
        """Every cap held against this dispatch that is spent, in report order."""
        hits = []
        for lvl in LEVELS:
            if level is not None and lvl != level:
                continue
            for key in _expected_order(hat, provider):
                if (lvl, key) not in self.model:
                    continue
                usd, source = self.model[(lvl, key)]
                spent = self.counter(lvl, key, provider)
                if spent >= usd:
                    hits.append((key, lvl, usd, spent, source))
        return hits

    @invariant()
    def the_recorded_caps_are_the_models(self):
        recorded = {(level, key): (entry["usd"], entry["source"])
                    for level, entries in self.caps.items() for key, entry in entries.items()}
        assert recorded == self.model
        assert all(entries for entries in self.caps.values()), "an empty level is recorded"

    @invariant()
    def the_first_spent_cap_follows_the_fixed_order(self):
        doc = self.spend_doc()
        for hat, provider in RUNS:
            expected = self._expected_hits(hat, provider)
            got = spend_caps.spent_cap(self.caps, doc, self.approach, hat, provider=provider)
            assert (got and (got.hat, got.level, got.cap, got.spend, got.source)) == (
                expected[0] if expected else None), (hat, provider, expected)
            if got:
                assert got.reason == spend_caps.exhausted_reason(got.hat, got.level)
            for level in LEVELS:
                restricted = self._expected_hits(hat, provider, level)
                only = spend_caps.spent_cap(self.caps, doc, self.approach, hat, level=level,
                                            provider=provider)
                assert (only and (only.hat, only.level, only.cap, only.spend, only.source)) == (
                    restricted[0] if restricted else None), (hat, provider, level)

    @invariant()
    def every_spent_cap_is_named_by_a_resume(self):
        got = {(c.hat, c.level, c.cap, c.spend, c.source)
               for c in spend_caps.spent_caps(self.caps, self.spend_doc(), self.approach)}
        expected = {(key, level, usd, self.counter(level, key, key), source)
                    for (level, key), (usd, source) in self.model.items()
                    if self.counter(level, key, key) >= usd}
        assert got == expected

    @invariant()
    def a_cap_is_warned_at_exactly_eighty_percent(self):
        doc = self.spend_doc()
        for hat, provider in RUNS:
            got = {(c.hat, c.level, c.cap, c.spend, c.source) for c in spend_caps.warnings_reached(
                self.caps, doc, self.approach, hat, provider)}
            expected = {
                (key, lvl, usd, self.counter(lvl, key, provider), source)
                for lvl in LEVELS for key in _expected_order(hat, provider)
                if (lvl, key) in self.model
                for usd, source in [self.model[(lvl, key)]]
                if Fraction(self.counter(lvl, key, provider)) >= Fraction(usd) * Fraction(4, 5)}
            assert got == expected, (hat, provider)

    @invariant()
    def has_cap_sees_the_hat_the_provider_and_the_total(self):
        for hat, provider in RUNS:
            expected = any((lvl, key) in self.model
                           for lvl in LEVELS for key in _expected_order(hat, provider))
            assert spend_caps.has_cap(self.caps, hat, provider) is expected, (hat, provider)


# --- the checkpoints the machine replaces, replayed as named sequences ------------------------------


def _replay(*steps) -> None:
    machine = SpendCapLadder()
    for number, (name, kwargs) in enumerate(steps, 1):
        try:
            getattr(machine, name)(**kwargs)
            for invariant_ in machine.invariants:
                invariant_.function(machine)
        except Exception as failure:
            raise AssertionError(f"step {number} ({name}): {type(failure).__name__}: {failure}") \
                from failure


def _resolved(*flags, registry=None, template=None):
    return ("resolve_the_layers", {"registry": registry or {}, "template": template or {},
                                    "flags": list(flags)})


LEGAL_SEQUENCES = {
    "all six spent: overall before per-approach, then hat, provider, total": [
        _resolved(*[(lvl, key, 1.0) for lvl in LEVELS for key in ("worker", PROVIDER, "total")]),
        ("spend", {"run": ("worker", PROVIDER), "cost": 1.0})],
    "a per-approach cap lets go when the next approach starts": [
        _resolved(("per_approach", "worker", 1.0)),
        ("spend", {"run": ("worker", None), "cost": 1.0}),
        ("a_new_approach_starts_with_fresh_counters", {})],
    "an overall cap stays spent across approaches": [
        _resolved(("overall", "worker", 1.0)),
        ("spend", {"run": ("worker", None), "cost": 1.0}),
        ("a_new_approach_starts_with_fresh_counters", {})],
    "a top-up lifts a spent cap, and the raised cap warns again at its new 80 %": [
        _resolved(("overall", "worker", 1.0)),
        ("spend", {"run": ("worker", None), "cost": 1.0}),
        ("warn_for_a_dispatch", {"run": ("worker", None)}),
        ("top_a_cap_up", {"level": "overall", "key": "worker", "usd": 4.0}),
        ("spend", {"run": ("worker", None), "cost": 2.0}),
        ("warn_for_a_dispatch", {"run": ("worker", None)})],
    "a top-up of a key with no cap is refused and changes nothing": [
        _resolved(("overall", "worker", 1.0)),
        ("top_a_cap_up", {"level": "per_approach", "key": "worker", "usd": 1.0})],
    "removing the last cap at a level leaves no level": [
        _resolved(("overall", "worker", 1.0)),
        ("remove_a_cap", {"level": "overall", "key": "worker"})],
    "a per-approach cap warns once in each approach": [
        _resolved(("per_approach", "total", 1.0)),
        ("spend", {"run": ("worker", None), "cost": 1.0}),
        ("warn_for_a_dispatch", {"run": ("worker", None)}),
        ("a_new_approach_starts_with_fresh_counters", {}),
        ("spend", {"run": ("worker", None), "cost": 1.0}),
        ("warn_for_a_dispatch", {"run": ("worker", None)})],
    "a cap on another provider never holds this one": [
        _resolved(("overall", OTHER_PROVIDER, 1.0)),
        ("spend", {"run": ("worker", PROVIDER), "cost": 2.0})],
    "a stronger layer replaces a weaker one's entry and is recorded with its own source": [
        _resolved(("overall", "worker", 2.0),
                  registry={"overall": {"worker": 1.0}}, template={"overall": {"worker": 4.0}})],
}


def test_every_checkpoint_keeps_the_ladder_and_the_model_in_step():
    for name, steps in LEGAL_SEQUENCES.items():
        try:
            _replay(*steps)
        except Exception as failure:
            raise AssertionError(f"checkpoint {name!r}: {failure}") from failure


def test_the_spend_cap_ladder_holds_for_every_generated_order_of_steps():
    run_state_machine_as_test(SpendCapLadder, settings=PINNED)


# --- the machine bites: one wrong rung planted into the ladder -----------------------------------


def _total_ahead_of_the_hat(real):
    """The planted rung: `total`'s caps are checked before the hat's, at either level."""
    def planted(caps, spend, approach, hat, *, level=None, provider=None):
        only_total = {lvl: {k: v for k, v in entries.items() if k == spend_caps.TOTAL}
                      for lvl, entries in caps.items() if isinstance(entries, dict)}
        return (real(only_total, spend, approach, hat, level=level, provider=provider)
                or real(caps, spend, approach, hat, level=level, provider=provider))
    return planted


def test_a_planted_wrong_rung_fails_the_machine(monkeypatch):
    real = spend_caps.spent_cap
    plants = {
        "total is checked before the hat": ("spent_cap", _total_ahead_of_the_hat(real)),
        "a warning at 90 % instead of 80 %": ("WARN_FRACTION", 0.9),
        "a top-up that sets instead of adds": (
            "apply_budget_specs",
            lambda caps, specs: {lvl: {k: {"usd": float(u or 0), "source": "budget"}
                                       for k, _kind, u in items if u is not None}
                                 for lvl, items in specs.items()}),
    }
    # No shrinking: a plant only has to be found, and a shrunk report adds nothing here.
    found = settings(PINNED, phases=[Phase.generate])
    for plant, (attribute, replacement) in plants.items():
        with monkeypatch.context() as patched:
            patched.setattr(spend_caps, attribute, replacement)
            try:
                run_state_machine_as_test(SpendCapLadder, settings=found)
            except (KeyboardInterrupt, SystemExit):
                raise
            except BaseException:  # an assertion, or a group of them: the plant was found
                continue
        raise AssertionError(f"plant {plant!r}: the machine passed against a planted wrong rung")


# --- the pure helpers the ladder stands on ---------------------------------------------------------


@PINNED
@given(spend=st.sampled_from([0.0, 0.5, 0.75, 0.8, 0.85, 1.0]), usd=st.sampled_from([1.0, 2.0]))
def test_warning_due_is_the_eighty_percent_line_and_a_cap_is_spent_at_its_amount(spend, usd):
    assert spend_caps.warning_due(spend, usd) is (spend >= usd * 0.8)
    held = spend_caps.spent_cap({"overall": {"worker": usd}}, {"overall": {"worker": spend}}, 1,
                                "worker")
    assert (held is not None) is (spend >= usd)
