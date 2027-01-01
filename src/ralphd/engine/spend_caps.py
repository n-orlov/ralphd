"""Spend caps (#321): the shape, the validation and the unpriceable check.

A run's caps live in `job.yaml` under `spend_caps:`, two maps -- `overall`
and `per_approach` -- each from a hat name (or the pseudo-hat `total`) to a
positive USD amount. `ralphctl start` resolves them per hat and per level
(registry `config.yaml` < template `job.yaml` < `--spend-cap` /
`--spend-cap-approach`) and records each entry with the layer that set it:

    spend_caps:
      overall:      {review: {usd: 20.0, source: flag}}
      per_approach: {total: {usd: 5.0, source: registry}}

The registry and template layers may spell an entry as a bare number
(`review: 20`) or in the recorded `{usd, source}` form; the engine reads the
recorded form, and nowhere else.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from . import state
from .config import MODEL_HATS, RETIRED_HATS, ZERO_PRICED_BASES, forced_basis
from .llm import _provider_key, _tier_leaf_ref
from .pricing import RATE_KEYS

TOTAL = "total"
CAP_KEYS: tuple[str, ...] = (*MODEL_HATS, TOTAL)
LEVELS: tuple[str, ...] = ("overall", "per_approach")
SOURCES: tuple[str, ...] = ("registry", "template", "flag", "budget")
UNPRICEABLE_REASON = "no price in the pricing chain"
# A provider cap key: the provider half of a pi `provider/model` ref.
PROVIDER_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
PROVIDER_SHAPE = "a provider name matching ^[a-z0-9][a-z0-9._-]*$"


class SpendCapError(ValueError):
    """A cap that does not validate; the message names the offender."""


def _amount(where: str, key: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SpendCapError(
            f"{where}: spend cap for {key!r} must be a positive USD amount, "
            f"got {value!r}")
    if not value > 0:
        raise SpendCapError(
            f"{where}: spend cap for {key!r} must be a positive USD amount, "
            f"got {value!r} (to remove a cap, leave it out)")
    return float(value)


def is_provider_key(key: object) -> bool:
    """True for a cap key that names a provider: a lowercase name of the
    provider shape that is not a hat name (a retired one included) or `total`."""
    return (isinstance(key, str) and key not in (*CAP_KEYS, *RETIRED_HATS)
            and PROVIDER_KEY_RE.fullmatch(key) is not None)


def names_provider_cap(raw: object) -> bool:
    """True when a `spendCaps` request body (level -> `HAT=USD` specs) has an
    entry whose key is a provider. Never raises: a malformed body or spec
    simply does not name one."""
    if not isinstance(raw, dict):
        return False
    for items in raw.values():
        if not isinstance(items, list):
            continue
        for item in items:
            if (isinstance(item, str)
                    and is_provider_key(item.partition("=")[0].strip())):
                return True
    return False


def check_key(where: str, key: object) -> str:
    """`key` when it is a hat name, `total` or a provider name; a key spelled
    as a hat name is that hat. Anything else raises, naming the valid hat
    names, `total` and the provider shape. A retired hat's name passes: the
    callers leave its cap out."""
    if key not in (*CAP_KEYS, *RETIRED_HATS) and not is_provider_key(key):
        raise SpendCapError(
            f"{where}: unknown spend cap key {key!r} "
            f"(valid names: {', '.join(CAP_KEYS)}, or {PROVIDER_SHAPE})")
    return key  # type: ignore[return-value]


def parse_level_map(where: str, raw: object) -> dict[str, float]:
    """One level's map, `{hat: number}` (or `{hat: {usd, source}}`), to
    `{hat: usd}`. Unknown keys and non-positive amounts raise."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise SpendCapError(f"{where}: must be a mapping of hat name to USD")
    out: dict[str, float] = {}
    for key, value in raw.items():
        check_key(where, key)
        if isinstance(value, dict):
            value = value.get("usd")
        if key not in RETIRED_HATS:
            out[key] = _amount(where, key, value)
    return out


def parse_block(where: str, raw: object) -> dict[str, dict[str, float]]:
    """A whole `spend_caps:` block to `{level: {hat: usd}}`, empty levels
    kept out. Anything but `overall` and `per_approach` is refused."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise SpendCapError(
            f"{where}: spend_caps must be a mapping with "
            f"{' and '.join(LEVELS)}")
    out: dict[str, dict[str, float]] = {}
    for level, body in raw.items():
        if level not in LEVELS:
            raise SpendCapError(
                f"{where}: unknown spend_caps level {level!r} "
                f"(valid levels: {', '.join(LEVELS)})")
        parsed = parse_level_map(f"{where} spend_caps.{level}", body)
        if parsed:
            out[level] = parsed
    return out


def parse_flag(flag: str, spec: str) -> tuple[str, float]:
    """`HAT=USD` from `--spend-cap` / `--spend-cap-approach`."""
    hat, sep, amount = str(spec).partition("=")
    hat = hat.strip()
    if not sep or not hat or not amount.strip():
        raise SpendCapError(
            f"{flag} {spec!r} must be HAT=USD, e.g. review=20 "
            f"(valid names: {', '.join(CAP_KEYS)})")
    check_key(flag, hat)
    try:
        value: object = float(amount)
    except ValueError:
        raise SpendCapError(
            f"{flag} {spec!r}: {amount.strip()!r} is not a number") from None
    return hat, _amount(flag, hat, value)


def resolve(registry: object, template: object, flag_overall: list[str] | None,
            flag_approach: list[str] | None) -> dict[str, dict[str, dict]]:
    """Merge the layers, weakest first, per hat and per level, into the
    recorded form `{level: {hat: {usd, source}}}`. A level with no entry is
    left out, so a run with no caps resolves to `{}`."""
    resolved: dict[str, dict[str, dict]] = {}
    layers = (("registry", parse_block("registry config.yaml", registry)),
              ("template", parse_block("template job.yaml", template)))
    for source, block in layers:
        for level, entries in block.items():
            for hat, usd in entries.items():
                resolved.setdefault(level, {})[hat] = {"usd": usd, "source": source}
    for level, flag, specs in (("overall", "--spend-cap", flag_overall),
                               ("per_approach", "--spend-cap-approach", flag_approach)):
        for spec in specs or []:
            hat, usd = parse_flag(flag, spec)
            if hat in RETIRED_HATS:
                continue
            resolved.setdefault(level, {})[hat] = {"usd": usd, "source": "flag"}
    return resolved


# ---------------------------------------------------------------------------
# `ralphctl budget --spend` / `--spend-approach` (#321 D)
# ---------------------------------------------------------------------------

BUDGET_ADD = "add"
BUDGET_SET = "set"
BUDGET_REMOVE = "remove"
_REMOVE_WORDS = ("0", "none")


def parse_budget_spec(flag: str, spec: str) -> tuple[str, str, float | None]:
    """`HAT=+USD` (top up), `HAT=USD` (set) or `HAT=0` / `HAT=none`
    (remove) from `budget --spend` / `--spend-approach`, as
    `(hat, kind, usd)` with `usd` None for a removal."""
    hat, sep, amount = str(spec).partition("=")
    hat, amount = hat.strip(), amount.strip()
    if not sep or not hat or not amount:
        raise SpendCapError(
            f"{flag} {spec!r} must be HAT=USD, HAT=+USD or HAT=none, e.g. "
            f"review=+5 (valid names: {', '.join(CAP_KEYS)})")
    check_key(flag, hat)
    if amount.lower() in _REMOVE_WORDS:
        return hat, BUDGET_REMOVE, None
    kind = BUDGET_ADD if amount.startswith("+") else BUDGET_SET
    try:
        value: object = float(amount.lstrip("+"))
    except ValueError:
        raise SpendCapError(
            f"{flag} {spec!r}: {amount!r} is not a number "
            "(expected e.g. +5, 20, 0 or none)") from None
    if not isinstance(value, float) or value != value or value in (
            float("inf"), float("-inf")):
        raise SpendCapError(f"{flag} {spec!r}: {amount!r} is not a finite number")
    if not value > 0:
        raise SpendCapError(
            f"{flag} {spec!r}: the amount must be a positive USD figure "
            "(to remove a cap, pass HAT=0 or HAT=none)")
    return hat, kind, value


def apply_budget_specs(caps: object, specs: dict[str, list[tuple[str, str, float | None]]],
                       ) -> dict[str, dict[str, dict]]:
    """The recorded caps after `specs` (`{level: [(hat, kind, usd), ...]}`,
    in order). A top-up of a hat with no cap at that level is refused; every
    entry a spec touches is recorded with source `budget`, the rest keep
    their source. Empty levels are left out, so removing the last cap leaves
    `{}`. `caps` is not modified."""
    out = {level: {hat: dict(entry) for hat, entry in entries.items()}
           for level, entries in (caps if isinstance(caps, dict) else {}).items()
           if isinstance(entries, dict)}
    for level, items in specs.items():
        flag = "--spend" if level == "overall" else "--spend-approach"
        entries = out.setdefault(level, {})
        for hat, kind, usd in items:
            if kind == BUDGET_REMOVE or hat in RETIRED_HATS:
                entries.pop(hat, None)
                continue
            if kind == BUDGET_ADD:
                current = _cap_usd(entries.get(hat))
                if current is None:
                    raise SpendCapError(
                        f"{flag} {hat}=+{usd:g}: {hat!r} has no "
                        f"{level.replace('_', '-')} cap to top up "
                        f"(set one with {flag} {hat}=USD)")
                usd = round(current + float(usd or 0), 6)
            entries[hat] = {"usd": float(usd or 0), "source": "budget"}
    return {level: entries for level, entries in out.items() if entries}


def normalize_recorded(raw: object) -> dict[str, dict[str, dict]]:
    """The engine's read of `job.yaml`'s `spend_caps:` -- the recorded form
    `{level: {hat: {usd, source}}}`. Validates like `parse_block`; an entry
    written without a source reads as source `unknown`."""
    block = parse_block("job.yaml", raw)
    sources: dict[str, dict[str, str]] = {}
    if isinstance(raw, dict):
        for level, body in raw.items():
            if isinstance(body, dict):
                sources[level] = {k: v.get("source") for k, v in body.items()
                                  if isinstance(v, dict) and v.get("source")}
    return {level: {hat: {"usd": usd,
                          "source": sources.get(level, {}).get(hat, "unknown")}
                    for hat, usd in entries.items()}
            for level, entries in block.items()}


def hat_models(job, hat: str) -> list[str | None]:
    """Every model ref `hat` may run on under `job`: its plain model, and for
    a tiered hat each configured tier leaf. Order is first seen."""
    plain = job.model_for(hat)
    refs: list[str | None] = [plain]
    tiers = job.tier_table_for(hat) if hasattr(job, "tier_table_for") else (
        job.model_tiers.get(hat) if isinstance(job.model_tiers, dict) else None)
    if isinstance(tiers, dict):
        refs += [_tier_leaf_ref(leaf, plain) for leaf in tiers.values()]
    return list(dict.fromkeys(refs))


def lineup_providers(job) -> dict[str, list[tuple[str, str]]]:
    """Every provider some model of `job`'s lineup runs on, as
    `{provider: [(hat, model), ...]}`: each hat's plain model and every tier
    leaf (`hat_models`). The provider is the text before the first `/` of a
    `provider/model` ref; a hat with no model has none."""
    out: dict[str, list[tuple[str, str]]] = {}
    for hat in MODEL_HATS:
        for model in hat_models(job, hat):
            if model:
                out.setdefault(_provider_key(model), []).append((hat, model))
    return out


def provider_caps(caps: object) -> set[str]:
    """The provider keys `caps` (`{level: {key: ...}}`) names at any level."""
    if not isinstance(caps, dict):
        return set()
    return {key for entries in caps.values() if isinstance(entries, dict)
            for key in entries if is_provider_key(key)}


def unused_provider_refusal(caps: object, job, *,
                            sources: tuple[str, ...] | None = None) -> str | None:
    """The refusal text for a provider cap no model of `job`'s lineup runs
    on, listing the providers in use; None when every provider key `caps`
    names is in use. `sources` limits the check to entries recorded with one
    of those sources (`{usd, source}` entries): an unused provider from the
    registry or a template is accepted and inert, one from a flag or from
    `budget` is a mistake the operator can correct, so it is refused."""
    in_use = lineup_providers(job)
    if sources is not None and isinstance(caps, dict):
        caps = {level: {key: entry for key, entry in entries.items()
                        if isinstance(entry, dict)
                        and entry.get("source") in sources}
                for level, entries in caps.items() if isinstance(entries, dict)}
    unused = sorted(provider_caps(caps) - set(in_use))
    if not unused:
        return None
    return (f"spend cap on {', '.join(repr(k) for k in unused)}: no model of "
            f"the lineup is on that provider (providers in use: "
            f"{providers_in_use(in_use)}; hat names: {', '.join(CAP_KEYS)})")


def providers_in_use(in_use: dict[str, list[tuple[str, str]]]) -> str:
    """`lineup_providers` as one phrase, each provider followed by the hats
    whose models run on it: `aigw-openai (planning, worker), anthropic
    (review)`; `none` for an empty lineup."""
    return ", ".join(
        f"{provider} ({', '.join(dict.fromkeys(hat for hat, _m in pairs))})"
        for provider, pairs in sorted(in_use.items())) or "none"


def unused_provider_spec_refusal(specs: dict, job) -> str | None:
    """The refusal for a `budget` spec (`{level: [(key, kind, usd)]}`) that
    names a provider no model of `job`'s lineup is on, whether it sets, tops
    up or removes its cap (`=0` / `=none`), listing the providers in use. Made
    before a top-up is applied, so a provider with no model is refused as
    such whether or not it already has a cap, and an inert registry or
    template cap is not removable through `budget`. Removing the cap of a
    provider in use is not refused."""
    named = {level: {key: {"usd": 1.0, "source": "budget"}
                     for key, _kind, _usd in items
                     if is_provider_key(key)}
             for level, items in specs.items()}
    return unused_provider_refusal(named, job)


def provider_specs_set(specs: dict) -> dict[str, dict[str, dict]]:
    """Every provider cap a `budget` spec (`{level: [(key, kind, usd)]}`)
    sets or tops up, as `{level: {provider: {usd, source}}}`, whether or not
    a later spec of the same request removes it again. The provider rules
    (an unpriceable model on that provider) judge each set or top-up as
    written, so `anthropic=+6` followed by `anthropic=none` is refused when
    `anthropic=+6` alone would be. Hat and `total` entries are left out."""
    out: dict[str, dict[str, dict]] = {}
    for level, items in specs.items():
        for key, kind, usd in items:
            if kind != BUDGET_REMOVE and is_provider_key(key):
                out.setdefault(level, {})[key] = {
                    "usd": float(usd or 0), "source": "budget"}
    return out


def unpriceable_hats(job, pricing, hats) -> list[tuple[str, str | None]]:
    """`(hat, model)` for each of `hats` whose resolved model has no rate in
    `pricing` (an engine `PricingSource` or None) and is not declared free."""
    out: list[tuple[str, str | None]] = []
    for hat in hats:
        for model in hat_models(job, hat):
            if pricing is not None and (pricing.rate_for(model) is not None
                                        or pricing.is_free(model)):
                continue
            out.append((hat, model))
    return out


def unpriceable_refusal(caps: dict[str, dict], job, pricing) -> str | None:
    """The refusal text for `caps` (`{level: {hat: ...}}`, any value shape),
    or None when every capped hat can be priced. A `total` cap needs every
    hat of the lineup priceable, a provider cap needs every lineup model on
    that provider priceable; each offender is named by hat and model."""
    capped = {hat for entries in caps.values() for hat in entries}
    providers = {k for k in capped if is_provider_key(k)}
    hats = list(MODEL_HATS) if TOTAL in capped else [h for h in MODEL_HATS if h in capped]
    bad = unpriceable_hats(job, pricing, hats)
    for hat, model in unpriceable_hats(job, pricing, MODEL_HATS):
        if (hat, model) not in bad and model and _provider_key(model) in providers:
            bad.append((hat, model))
    bad.sort(key=lambda hm: MODEL_HATS.index(hm[0]))
    if not bad:
        return None
    lines = [f"hat {hat!r} (model {model or 'unset'}): {UNPRICEABLE_REASON}"
             for hat, model in bad]
    if TOTAL in capped:
        head = "a spend cap on total needs every hat priceable"
    elif hats:
        head = "a spend cap needs a priceable hat"
    else:
        named = sorted({_provider_key(m) for _h, m in bad if m} & providers)
        head = (f"a spend cap on the {', '.join(repr(p) for p in named)} "
                f"provider needs every model on it priceable")
    return head + ":\n  " + "\n  ".join(lines) + (
        "\n  (add the model to `pricing:` in the registry config.yaml, or set "
        "price_strategy, or drop the cap)")


def refusal(caps: dict[str, dict], job, pricing, *,
            unused_sources: tuple[str, ...] | None = None) -> str | None:
    """The one refusal `start` and `budget` make for `caps` under `job`: an
    unused provider first (only from `unused_sources` when given), then an
    unpriceable one."""
    return (unused_provider_refusal(caps, job, sources=unused_sources)
            or unpriceable_refusal(caps, job, pricing))


# ---------------------------------------------------------------------------
# Enforcement (#321): which cap is spent, and what an unpriced iteration counts
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SpentCap:
    """One cap whose spend has reached it. `hat` is the cap's key (a hat
    name or `total`), `level` is `overall` or `per_approach`."""

    hat: str
    level: str
    cap: float
    spend: float
    source: str = "unknown"

    @property
    def reason(self) -> str:
        """The `exhausted` reason this cap ends a run with."""
        return exhausted_reason(self.hat, self.level)


def exhausted_reason(hat: str, level: str) -> str:
    """`spend:<hat>` for an overall cap (`spend:total` for the run total),
    `spend:<hat>:approach` for a per-approach cap on the last approach."""
    return f"spend:{hat}" + (":approach" if level == "per_approach" else "")


def is_spend_reason(value: object) -> bool:
    return isinstance(value, str) and value.startswith("spend:")


def event_kind(key: str) -> dict[str, str]:
    """The `kind` a `spend.*` event adds for a cap on `key`: `{"kind":
    "provider"}` for a provider cap, nothing for a hat or `total` (their
    events keep the 0.39 fields)."""
    return {"kind": "provider"} if is_provider_key(key) else {}


def _cap_usd(entry: object) -> float | None:
    usd = entry.get("usd") if isinstance(entry, dict) else entry
    if isinstance(usd, bool) or not isinstance(usd, (int, float)) or usd <= 0:
        return None
    return float(usd)


def has_cap(caps: object, hat: str, provider: str | None = None) -> bool:
    """True iff `hat`, `provider` (the provider of the model about to run) or
    `total` carries a cap at either level."""
    if not isinstance(caps, dict):
        return False
    names = (hat, TOTAL) + ((provider,) if provider and is_provider_key(provider) else ())
    return any(isinstance(entries, dict) and any(n in entries for n in names)
               for entries in caps.values())


def has_provider_caps(caps: object) -> bool:
    """True iff any cap, at either level, names a provider."""
    return isinstance(caps, dict) and any(
        isinstance(entries, dict) and any(is_provider_key(n) for n in entries)
        for entries in caps.values())


def spent_cap(caps: object, spend: object, approach: object,
              hat: str, *, level: str | None = None,
              provider: str | None = None) -> SpentCap | None:
    """The first cap `hat` is blocked by, or None. The hat's own caps, the
    caps of `provider` (the provider of the model ref about to be dispatched)
    and `total`'s are checked at both levels, overall first (an overall cap
    ends the run whatever the approach says), and within a level in the order
    hat, provider, `total`; a cap is spent once the counter reaches it.
    `level` restricts the check to one level."""
    if not isinstance(caps, dict) or not caps:
        return None
    provider = provider if is_provider_key(provider) else None
    doc = spend if isinstance(spend, dict) else {}
    overall = doc.get("overall") if isinstance(doc.get("overall"), dict) else {}
    by_approach = (doc.get("byApproach")
                   if isinstance(doc.get("byApproach"), dict) else {})
    key = str(approach if isinstance(approach, int)
              and not isinstance(approach, bool) and approach > 0 else 1)
    bucket = by_approach.get(key) if isinstance(by_approach.get(key), dict) else {}
    provs = doc.get("providers") if isinstance(doc.get("providers"), dict) else {}
    prov_by = (provs.get("byApproach")
               if isinstance(provs.get("byApproach"), dict) else {})
    prov_levels = {
        "overall": provs.get("overall") if isinstance(provs.get("overall"), dict) else {},
        "per_approach": prov_by.get(key) if isinstance(prov_by.get(key), dict) else {}}
    names = [hat] + ([provider] if provider else []) + [TOTAL]
    for lvl, counters in (("overall", overall), ("per_approach", bucket)):
        if level is not None and lvl != level:
            continue
        entries = caps.get(lvl)
        if not isinstance(entries, dict):
            continue
        for name in dict.fromkeys(names):
            usd = _cap_usd(entries.get(name))
            # A provider key is never a hat name or `total` (`is_provider_key`),
            # so only the provider's own cap reads the provider counters.
            counter = prov_levels[lvl] if provider and name == provider else counters
            spent = counter.get(name) or 0
            if usd is not None and spent >= usd:
                entry = entries.get(name)
                source = entry.get("source") if isinstance(entry, dict) else None
                return SpentCap(name, lvl, usd, float(spent), source or "unknown")
    return None


WARN_FRACTION = 0.8


def warning_key(cap: SpentCap, approach: object) -> str:
    """What marks `cap` as already warned about: its level, the approach (a
    per-approach cap warns once in each), its key and its amount, so a cap
    raised past the warning point warns again at its new 80 %."""
    where = cap.level
    if cap.level == "per_approach":
        where += f":{approach if isinstance(approach, int) else 1}"
    return f"{where}:{cap.hat}:{cap.cap:g}"


def warning_due(spend: float, usd: float) -> bool:
    """True once `spend` has reached 80 % of `usd`."""
    return spend >= usd * WARN_FRACTION


def warnings_reached(caps: object, spend: object, approach: object,
                     hat: str, provider: str | None = None) -> list[SpentCap]:
    """Every cap `hat` is held against (its own, the caps of `provider` -- the
    provider of the model it ran on -- and `total`'s, at both levels) whose
    counter has reached 80 % of it, as `SpentCap`s carrying the counter. Dedup
    is the caller's (`warning_key`)."""
    found: list[SpentCap] = []
    if not isinstance(caps, dict) or not caps:
        return found
    provider = provider if is_provider_key(provider) else None
    doc = spend if isinstance(spend, dict) else {}
    overall, bucket = _counters(doc, approach)
    p_overall, p_bucket = provider_counters(doc, approach)
    names = [hat] + ([provider] if provider else []) + [TOTAL]
    for lvl, counters, p_counters in (("overall", overall, p_overall),
                                      ("per_approach", bucket, p_bucket)):
        entries = caps.get(lvl)
        if not isinstance(entries, dict):
            continue
        for name in dict.fromkeys(names):
            usd = _cap_usd(entries.get(name))
            spent = float((p_counters if provider and name == provider
                           else counters).get(name) or 0)
            if usd is not None and warning_due(spent, usd):
                entry = entries.get(name)
                source = entry.get("source") if isinstance(entry, dict) else None
                found.append(SpentCap(name, lvl, usd, spent, source or "unknown"))
    return found


def spent_caps(caps: object, spend: object, approach: object) -> list[SpentCap]:
    """Every cap, at either level, whose counter has reached it -- what a
    `resume` of a spend-exhausted run names while it stays refused. The
    per-approach counters are the bucket of `approach`."""
    found: list[SpentCap] = []
    if not isinstance(caps, dict):
        return found
    for level in LEVELS:
        entries = caps.get(level)
        if not isinstance(entries, dict):
            continue
        for name in entries:
            hit = spent_cap({level: {name: entries[name]}}, spend, approach,
                            name, level=level,
                            provider=name if is_provider_key(name) else None)
            if hit is not None:
                found.append(hit)
    return found


def is_unpriced(usage: object) -> bool:
    """True when `usage` billed tokens that nothing priced: a stamped
    iteration with `listEquivalentUnpricedTokens`, a route that quoted no
    price (or an implausible zero) and was not derived, or a subscription
    iteration that never got its list-equivalent figure. A route the operator
    declared free is priced at $0 by declaration."""
    if not isinstance(usage, dict) or not state.billable_tokens(usage):
        return False
    if state._list_unpriced_tokens(usage) > 0:
        return True
    # A subscription iteration is always `costFree`, but only its SDK list
    # price counts; until that figure arrives (a live iteration, or one killed
    # before its result) its tokens are unpriced.
    if usage.get("costBasis") == state.COST_BASIS_SUBSCRIPTION:
        return not state._is_number(usage.get("listEquivalentUSD"))
    if usage.get("costFree") is True:
        return False
    return bool((usage.get("costPriced") is False or state.is_zero_quote(usage))
                and usage.get("costDerived") is not True)


def rate_dict(rate: object) -> dict[str, float]:
    return {key: rate.per_mtok(key) for key in RATE_KEYS}  # type: ignore[attr-defined]


def estimate_usd(usage: dict, rate: object) -> float:
    """What `usage`'s tokens cost at `rate` (USD per million tokens). When
    the iteration reported only a total, every token is priced at the rate's
    dearest counter -- an upper bound, never a $0."""
    total = 0.0
    seen = False
    for key in RATE_KEYS:
        tokens = usage.get(key)
        if state._is_number(tokens) and tokens > 0:
            seen = True
            total += tokens * rate.per_mtok(key) / 1_000_000  # type: ignore[attr-defined]
    if not seen:
        tokens = state._token_total(usage) or 0
        top = max(rate.per_mtok(key) for key in RATE_KEYS)  # type: ignore[attr-defined]
        total = tokens * top / 1_000_000
    return round(total, 6)


def counted_spend(usage: object, model: str | None,
                  pricing: object) -> tuple[float, dict | None]:
    """`(amount, unpriced)`: what an iteration counts against a cap. A priced
    iteration counts `state.iteration_spend`, with `unpriced` None. An
    unpriced one counts the dearer of that and its tokens at the highest rate
    `pricing` knows for `model`'s family -- never $0 -- and `unpriced` names
    the rate used (`None` when the chain holds no rate at all)."""
    base = state.iteration_spend(usage)
    if not is_unpriced(usage):
        return base, None
    rate = pricing.family_rate(model) if pricing is not None else None
    if rate is None:
        return base, {"rate": None, "estimateUSD": base}
    estimate = estimate_usd(usage, rate)  # type: ignore[arg-type]
    return max(base, estimate), {"rate": rate_dict(rate), "estimateUSD": estimate}


# ---------------------------------------------------------------------------
# Mid-iteration interrupt (#321, C): the running cost of a live iteration
# ---------------------------------------------------------------------------

def running_spend(usage: object, model: str | None, pricing: object) -> float:
    """What a live iteration has spent so far, from the usage a runner folded
    after its latest message. A priced iteration is exactly
    `state.iteration_spend` (pi, codex and an opted-in claude-code endpoint
    call fold a quoted or derived price per message; a subscription
    claude-code call in a run is watched without a table, E.6). An unpriced
    one is its tokens so far at the rate the chain holds for `model` (the
    highest rate of its family when the chain holds none for that very id),
    never $0. The boundary
    count of an unpriced iteration uses the family's highest rate, so a cap
    this figure crosses is a cap the boundary sees crossed as well."""
    base = state.iteration_spend(usage)
    if not is_unpriced(usage) or pricing is None:
        return base
    rate = pricing.rate_for(model) or pricing.family_rate(model)  # type: ignore[attr-defined]
    if rate is None:
        return base
    return max(base, estimate_usd(usage, rate))  # type: ignore[arg-type]


@dataclass
class SpendWatch:
    """The caps one live iteration is held against. A runner folds each
    message's cost into the iteration's usage, then calls `observe` with the
    running cost; when a capped key's own prior spend (the hat's counter, the
    provider's, or the run total) plus that cost reaches its cap the watch records the crossing, emits `spend.interrupted` once and the runner
    ends the iteration through its `iteration_timeout_s` kill path.

    `caps` is `job.yaml`'s recorded `{level: {hat: {usd, source}}}`; `prior`
    the counters before this iteration (`{"overall": {name: usd},
    "per_approach": {name: usd}}`, the current approach's bucket for the
    second); `emit(event, **fields)` is the run's event writer."""

    caps: dict
    hat: str
    prior: dict
    emit: Callable[..., object] | None = None
    # `warn(cap)` is told of every cap the running spend has brought to 80 %
    # (the callee dedups); None for a watch that does not warn.
    warn: Callable[[SpentCap], object] | None = None
    crossed: SpentCap | None = None
    overshoot: float = 0.0
    # The provider of the model this iteration runs on (v0.40): a cap keyed by
    # that provider is held against `prior[level][provider]` plus the running
    # cost, after the hat's own and before `total`'s. None for no provider.
    provider: str | None = None

    def observe(self, running: float) -> SpentCap | None:
        """The first cap `prior + running` reaches, or None. Once a cap is
        crossed the watch keeps that crossing and emits nothing more."""
        if self.crossed is not None:
            return self.crossed
        for level in LEVELS:
            entries = self.caps.get(level) if isinstance(self.caps, dict) else None
            if not isinstance(entries, dict):
                continue
            counters = self.prior.get(level) if isinstance(self.prior, dict) else None
            counters = counters if isinstance(counters, dict) else {}
            names = [self.hat]
            if self.provider and is_provider_key(self.provider):
                names.append(self.provider)
            names.append(TOTAL)
            for name in dict.fromkeys(names):
                usd = _cap_usd(entries.get(name))
                if usd is None:
                    continue
                spend = round(float(counters.get(name) or 0) + running, 6)
                entry = entries.get(name)
                source = entry.get("source") if isinstance(entry, dict) else None
                if self.warn is not None and warning_due(spend, usd):
                    self.warn(SpentCap(name, level, usd, spend,
                                       source or "unknown"))
                if spend >= usd:
                    self.crossed = SpentCap(name, level, usd, spend,
                                            source or "unknown")
                    self.overshoot = round(spend - usd, 6)
                    if self.emit is not None:
                        self.emit("spend.interrupted", hat=name, level=level,
                                  cap=usd, spend=spend,
                                  overshoot=self.overshoot,
                                  source=self.crossed.source,
                                  iterationHat=self.hat,
                                  **event_kind(name))
                    return self.crossed
        return None


# ---------------------------------------------------------------------------
# Display (#321 E): spend against caps on status, GET /status and cost
# ---------------------------------------------------------------------------

NOTIONAL_NOTE = "notional, list-equivalent"


def _route_basis(job, harness: str, model: str | None) -> str | None:
    """The billing basis of `harness` running on `model` under `job`: the
    harness's forced basis unless the route is an opted-in claude-code
    endpoint (E.6), else the job's stamped basis, None for an unstamped run."""
    forced = forced_basis(harness, model, getattr(job, "anthropic_compatible", None))
    if forced is not None:
        return forced
    billing = job.billing_for(harness, model)
    return billing[1] if billing else None


def notional_hats(job) -> set[str]:
    """The cap keys whose counted spend is notional under `job`: a hat whose
    route bills nothing per token (a subscription, or a route declared free)
    counts its list-equivalent price, so its figure is never a bill. `total`
    is notional when any hat is.

    E.6: a hat is judged on every model it may run on (its plain model and
    each tier rung, `hat_models`): one rung on a zero-priced route makes it
    potentially notional, whatever the other rungs bill."""
    out: set[str] = set()
    for hat in MODEL_HATS:
        harness = job.harness_for(hat)
        if any(_route_basis(job, harness, model) in ZERO_PRICED_BASES
               for model in hat_models(job, hat)):
            out.add(hat)
    if out:
        out.add(TOTAL)
    return out


def _counters(spend: object, approach: object) -> tuple[dict, dict]:
    doc = spend if isinstance(spend, dict) else {}
    overall = doc.get("overall") if isinstance(doc.get("overall"), dict) else {}
    by_approach = (doc.get("byApproach")
                   if isinstance(doc.get("byApproach"), dict) else {})
    key = str(approach if isinstance(approach, int)
              and not isinstance(approach, bool) and approach > 0 else 1)
    bucket = by_approach.get(key) if isinstance(by_approach.get(key), dict) else {}
    return overall, bucket


def provider_counters(spend: object, approach: object) -> tuple[dict, dict]:
    """The per-provider counters of `spend` (`spend.providers`): the run's
    overall ones, and those of `approach`'s bucket."""
    doc = spend if isinstance(spend, dict) else {}
    provs = doc.get("providers") if isinstance(doc.get("providers"), dict) else {}
    return _counters(provs, approach)


def _level_cell(entries: object, name: str, counters: dict) -> dict | None:
    usd = _cap_usd(entries.get(name)) if isinstance(entries, dict) else None
    if usd is None:
        return None
    entry = entries.get(name)
    source = entry.get("source") if isinstance(entry, dict) else None
    return {"cap": usd, "spend": round(float(counters.get(name) or 0), 6),
            "source": source or "unknown"}


KIND_HAT, KIND_PROVIDER, KIND_TOTAL = "hat", "provider", "total"
INERT_NOTE = "unused, inert cap"


def cap_kind(key: str) -> str:
    """What a cap key is: `hat`, `provider` or `total`."""
    if key == TOTAL:
        return KIND_TOTAL
    return KIND_PROVIDER if is_provider_key(key) else KIND_HAT


def _ordered_keys(caps: dict) -> list[str]:
    """The capped keys in display order: hats in lineup order, then providers
    (by name), then `total`."""
    named = {name for level in LEVELS if isinstance(caps.get(level), dict)
             for name in caps[level]}
    hats = [k for k in CAP_KEYS if k in named and k != TOTAL]
    providers = sorted(k for k in named if is_provider_key(k))
    return hats + providers + ([TOTAL] if TOTAL in named else [])


def lineup_hats(job) -> dict[str, list[str]]:
    """`{provider: [hat, ...]}` for the hats whose models run on each
    provider (`lineup_providers`), in lineup order."""
    return {provider: list(dict.fromkeys(hat for hat, _m in pairs))
            for provider, pairs in lineup_providers(job).items()}


def _entry_label(name: str, hats: list[str]) -> str:
    """`aigw-openai (verify, review)`; `(no hat)` when none runs on it."""
    return f"{name} ({', '.join(hats) if hats else 'no hat'})"


def _cap_entry(name: str, notional, lineup: dict | None) -> dict:
    """The fields every display entry carries: `hat` (the cap's key, whatever
    its kind), `kind`, `notional`, `label` and, for a provider, `hats` (the
    hats whose models run on it) and `inert` (no model of the lineup is on
    it)."""
    kind = cap_kind(name)
    entry: dict = {"hat": name, "kind": kind, "notional": name in notional}
    if kind == KIND_PROVIDER:
        hats = list((lineup or {}).get(name) or [])
        entry["hats"] = hats
        entry["inert"] = lineup is not None and name not in lineup
        entry["notional"] = bool(set(hats) & set(notional))
        entry["label"] = _entry_label(name, hats)
    else:
        entry["label"] = name
    return entry


def format_cap_usd(usd: float) -> str:
    """`$150` for a whole cap, `$7.50` otherwise."""
    return f"${usd:.0f}" if float(usd).is_integer() else f"${usd:.2f}"


def format_cell(cell: dict) -> str:
    return f"${cell['spend']:.2f} / {format_cap_usd(cell['cap'])}"


def status_entries(caps: object, spend: object, approach: object,
                   notional: set[str] | frozenset[str] = frozenset(),
                   lineup: dict[str, list[str]] | None = None) -> list[dict]:
    """One entry per capped hat, capped provider and `total` for `status`,
    `status --json` and `GET /status`: `{hat, kind, notional, label,
    overall, perApproach, line}` (`hat` is the cap's key, `kind` is `hat`,
    `provider` or `total`), each level `{cap, spend, source}` or null when
    that level carries no cap; `perApproach` is the current approach's
    bucket. A provider entry also carries `hats` (the hats whose models run
    on it, from `lineup`, `{provider: [hat, ...]}`) and `inert` (no model of
    the lineup is on it); it is notional when any of its hats is. Hats come
    first, then providers, then `total`. A run with no caps gives `[]`, so
    the surfaces print nothing and publish no key."""
    if not isinstance(caps, dict) or not any(
            isinstance(caps.get(level), dict) and caps[level] for level in LEVELS):
        return []
    overall, bucket = _counters(spend, approach)
    p_overall, p_bucket = provider_counters(spend, approach)
    entries = []
    for name in _ordered_keys(caps):
        prov = cap_kind(name) == KIND_PROVIDER
        e = _cap_entry(name, notional, lineup)
        e["overall"] = _level_cell(caps.get("overall"), name,
                                   p_overall if prov else overall)
        e["perApproach"] = _level_cell(caps.get("per_approach"), name,
                                       p_bucket if prov else bucket)
        entries.append(e)
    width = max((len(e["label"]) for e in entries), default=0)
    for e in entries:
        e["line"] = format_status_line(e, width)
    return entries


def format_status_line(entry: dict, width: int = 0) -> str:
    """`review  $38.10 / $150 overall · $12.40 / $50 this approach`, with a
    trailing ` (notional, list-equivalent)` on a notional entry and
    ` (unused, inert cap)` on a provider cap no model is on. A provider's
    name is followed by its hats: `aigw-openai (verify, review)  $21.40 /
    $100 overall`. A level with no cap is left out."""
    parts = []
    if entry.get("overall"):
        parts.append(f"{format_cell(entry['overall'])} overall")
    if entry.get("perApproach"):
        parts.append(f"{format_cell(entry['perApproach'])} this approach")
    label = entry.get("label") or entry["hat"]
    line = f"{label:<{max(width, len(label))}}  " + " · ".join(parts)
    if entry.get("notional"):
        line += f"  ({NOTIONAL_NOTE})"
    if entry.get("inert"):
        line += f"  ({INERT_NOTE})"
    return line


def bar_entries(entries: object) -> list[dict]:
    """One bar per cap for the hub's run detail, from `status_entries`' shape
    (what `GET /status` serves as `spendCaps`): `{hat, kind, level, label, cap,
    spend, percent, notional, text}`. `kind` is `hat`, `provider` or `total`
    (as on the entry) and `hat` is the cap's key; a provider bar's `label` is
    the entry's `aigw-openai (worker, review)` naming the provider and the
    hats on it, and it also carries `hats` and `inert`. `level` is `overall`
    or `per_approach`;
    `percent` is spend over cap clamped to 0..100; `text` is the figure line
    (`$38.10 / $150`, marked notional on a notional hat). No entries give
    `[]`, so a run with no caps draws no bar."""
    bars: list[dict] = []
    if not isinstance(entries, list):
        return bars
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        for level, key, label in (("overall", "overall", "overall"),
                                  ("per_approach", "perApproach", "this approach")):
            cell = entry.get(key)
            if not isinstance(cell, dict) or not cell.get("cap"):
                continue
            notional = bool(entry.get("notional"))
            text = f"{format_cell(cell)} {label}"
            if notional:
                text += f" ({NOTIONAL_NOTE})"
            kind = entry.get("kind") or KIND_HAT
            bar = {
                "hat": entry.get("hat"), "kind": kind, "level": level,
                "label": f"{entry.get('label') or entry.get('hat')} {label}",
                "cap": cell["cap"], "spend": cell["spend"],
                "percent": round(min(100.0, max(
                    0.0, 100.0 * float(cell["spend"]) / float(cell["cap"]))), 1),
                "notional": notional, "text": text,
            }
            if kind == KIND_PROVIDER:
                bar["hats"] = list(entry.get("hats") or [])
                bar["inert"] = bool(entry.get("inert"))
            bars.append(bar)
    return bars


def _approach_numbers(by_approach: dict) -> list[int]:
    """The approach numbers keyed in a `byApproach` map, or `[1]`."""
    return sorted(int(k) for k in by_approach if str(k).isdigit()) or [1]


def cost_entries(caps: object, spend: object,
                 notional: set[str] | frozenset[str] = frozenset(),
                 lineup: dict[str, list[str]] | None = None) -> list[dict]:
    """One entry per capped hat, capped provider and `total` for `ralphctl
    cost`: `{hat, kind, notional, label, overall, approaches}` (plus `hats`
    and `inert` on a provider, as in `status_entries`), `overall` as in
    `status_entries` and `approaches` a list of `{approach, cap, spend,
    source}` for every approach with counters (or the first, when none ran)
    -- empty when the key has no per-approach cap. No caps gives `[]`."""
    if not isinstance(caps, dict) or not any(
            isinstance(caps.get(level), dict) and caps[level] for level in LEVELS):
        return []
    doc = spend if isinstance(spend, dict) else {}
    overall = doc.get("overall") if isinstance(doc.get("overall"), dict) else {}
    by_approach = (doc.get("byApproach")
                   if isinstance(doc.get("byApproach"), dict) else {})
    provs = doc.get("providers") if isinstance(doc.get("providers"), dict) else {}
    p_overall = provs.get("overall") if isinstance(provs.get("overall"), dict) else {}
    p_by = provs.get("byApproach") if isinstance(provs.get("byApproach"), dict) else {}
    # A hat or total row enumerates the persisted hat approach set. A provider
    # row enumerates every approach either side represents: a legacy run's
    # provider buckets are rebuilt from the iteration records and can hold an
    # approach whose hat bucket was never persisted, and an approach with hat
    # spend but no provider cell is still an approach the provider cap
    # governs (its attributable spend is zero).
    numbers = _approach_numbers(by_approach)
    p_numbers = sorted({int(k) for k in (*by_approach, *p_by) if str(k).isdigit()}
                       ) or [1]
    out = []
    for name in _ordered_keys(caps):
        prov = cap_kind(name) == KIND_PROVIDER
        approaches = []
        for n in (p_numbers if prov else numbers):
            bucket = (p_by if prov else by_approach).get(str(n))
            cell = _level_cell(caps.get("per_approach"), name,
                               bucket if isinstance(bucket, dict) else {})
            if cell is not None:
                approaches.append({"approach": n, **cell})
        e = _cap_entry(name, notional, lineup)
        e["overall"] = _level_cell(caps.get("overall"), name,
                                   p_overall if prov else overall)
        e["approaches"] = approaches
        out.append(e)
    return out


def run_entries(job, status: object, *, cost: bool = False,
                run_root=None) -> list[dict]:
    """The display entries for a run from its `JobConfig` and status
    document: `status_entries`, or `cost_entries` with `cost=True`. Given
    `run_root` (a reader of a run dir on disk, not of the engine's own live
    answer), the counters are the persisted ones with the provider counters
    of a legacy run rebuilt from its iteration records (`state.status_spend`),
    so a spent provider cap of an upgraded run shows its true amount; a run
    with no provider cap has nothing rebuilt."""
    status = status if isinstance(status, dict) else {}
    caps = job.spend_caps
    if run_root is not None and has_provider_caps(caps):
        # Only a run with a provider cap needs counters its status.json may
        # not hold; a hat-only run's persisted counters are shown as 0.39
        # showed them, whatever its iteration records say.
        status = state.with_effective_spend(status, run_root)
    notional = notional_hats(job)
    lineup = lineup_hats(job)
    if cost:
        return cost_entries(caps, status.get("spend"), notional, lineup)
    return status_entries(caps, status.get("spend"), status.get("approach"),
                          notional, lineup)
