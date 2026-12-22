"""Runtime LLM env + pi config fragment CRUD (PRD req 10, `PUT /config/llm`).

`ralphctl start --llm <profile>` resolves a profile *once*, on the host, at
container start (docs/llm-profiles.md); this module is the *mid-run* path:
`PUT /config/llm` (called directly -- there is no `ralphctl llm set` wrapper)
lets the operator rotate an expired key / switch endpoints without restarting
the container.

Two pieces, both container-local -- never the run dir, never events.jsonl,
never the job config (mirrors creds.py's secrecy discipline):

- `env`: fully replaces the env-override set, written to
  `<overlay>/llm/env.json`. `LoopSupervisor` reads it fresh via
  `current_env()` every iteration (same pattern as `_creds_note()`) and
  merges it into the next `pi` subprocess's environment.
- `pi`: a `models.json`-shaped fragment (`{"providers": {...}}`),
  deep-merged into `~/.pi/agent/models.json` *immediately* -- the same file
  `pi` itself reads -- so it's in effect for the very next invocation.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable, Mapping
from pathlib import Path

from .config import OVERLAY_DIR
from .providers import ENDPOINT_NOT_CONFIGURED, anthropic_endpoint_model


def _env_path() -> Path:
    return OVERLAY_DIR / "llm" / "env.json"


def pi_agent_dir(home: Path) -> Path:
    """`<home>/.pi/agent` -- pi's own config directory. `home` is required
    (task 006, #83 class): this used to default a missing `home` to the
    process's own ambient `$HOME`, which is exactly right for the one real
    caller that has a home to give it (`apply_llm`, the engine's own
    mid-run `PUT /config/llm` handler) but gave a silent, unreviewed
    fallback to every OTHER caller instead of a loud error -- the same
    failure shape `place_skills()` (task 002) and `provider_keys()`/
    `check_hat_routes()` (task 004) already closed. `apply_llm` now takes
    `home` from ITS caller (`engine/api.py`'s `put_llm`, via
    `skills.ambient_home()`) and passes it through here explicitly."""
    return home / ".pi" / "agent"


class UnroutableHatModel(RuntimeError):
    """Raised by `check_hat_routes` (task 009, PRD requirement D, #60
    pillar 4) when a configured hat's model ref names a provider this
    profile's own `~/.pi/agent/models.json` does not declare. The message
    already names the hat, the offending ref, and the provider keys that
    ARE available -- callers (main.py's startup path) need no further
    formatting, just `str(exc)`.
    """


def provider_keys(*, home: Path) -> list[str]:
    """The provider keys this profile's own pi config declares --
    `~/.pi/agent/models.json`'s top-level `providers` object -- read
    locally from disk, never by calling a gateway (requirement D:
    "Reaching the gateway to enumerate models at startup is not
    required"). `[]` when the file is absent, unparsable, or carries no
    `providers` object -- `check_hat_routes` treats that as "nothing
    declared yet", never as "nothing is ever routable" (see its own
    docstring for why).

    `home` is required and keyword-only -- no ambient `$HOME` fallback --
    so a caller that omits it gets a `TypeError` before any filesystem
    read, the same refusal `place_skills()` already enforces (task 002,
    #83) for the same reason: silently rebuilding a caller's home from
    the process's own ambient environment is exactly the failure mode
    that lost a placed skill.
    """
    models_path = pi_agent_dir(home) / "models.json"
    if not models_path.exists():
        return []
    try:
        doc = json.loads(models_path.read_text())
    except (json.JSONDecodeError, OSError):
        return []
    providers = doc.get("providers") if isinstance(doc, dict) else None
    return sorted(providers) if isinstance(providers, dict) else []


def _provider_key(ref: str) -> str:
    """The provider half of a pi `provider/model` ref -- the text before
    the first `/`, or the whole ref when it carries none (an obviously
    unroutable shape either way, so still worth naming in the error)."""
    return ref.split("/", 1)[0]


def _tier_leaf_ref(leaf: object, fallback_ref: str | None) -> str | None:
    """Task 005 (#68): the model half of one `model_tiers[hat][tier]`
    leaf, mirroring `tiers._bundle_from_leaf`'s own model-field resolution
    (a plain string names the ref outright; a mapping may name `model`
    explicitly and otherwise inherits the hat's plain answer; anything
    else inherits unchanged) -- deliberately NOT calling into
    `tiers.default_host_map`/`resolve_bundle` themselves, so this
    read-only startup sanity check stays outside those two functions' own
    guarded "exactly one call site" invariant
    (`tests/test_tier_dispatch.py::test_resolver_has_exactly_one_call_site_
    in_src`), which is about the live DISPATCH pathway (`loop.py`), never
    this validation pass. Thinking/effort are irrelevant to routability so
    this helper, unlike `_bundle_from_leaf`, resolves the model ref alone.
    """
    if isinstance(leaf, str):
        return leaf
    if isinstance(leaf, dict):
        return leaf.get("model", fallback_ref)
    return fallback_ref


def check_ref_route(harness: str, ref: str | None, decls: dict | None = None,
                    *, where: str = "the model",
                    anthropic: dict | None = None) -> None:
    """The harness half of the route check, for one ref: a claude-code ref must
    be `anthropic/*`; a codex ref must be OpenAI-family -- its provider
    declares `wire: openai-responses` (`decls`), else the `"openai"` substring
    decides. `check_hat_routes` applies it to every hat and tier rung, and
    `ralphctl llm test` to the one pair it pings, so a run and a ping route
    the same. Any other harness, and an empty ref, pass.

    E.6: a claude-code ref that is a key of the profile's `anthropic_compatible`
    `models` (`anthropic`, the persisted block) routes to that endpoint and is
    accepted whatever its provider is spelled like; every other claude-code
    ref still has to be `anthropic/*`."""
    from .config import _model_family
    if not ref:
        return
    key = _provider_key(ref)
    if harness == "claude-code":
        if anthropic_endpoint_model(anthropic, ref) is not None:
            return
        if key != "anthropic":
            raise UnroutableHatModel(
                f"{where} runs on the claude-code harness but is "
                f"configured with model {ref!r}, whose provider "
                f"{key!r} is not 'anthropic'; the claude-code harness "
                f"only serves anthropic models")
    elif harness == "codex":
        if _model_family(ref, decls) != "openai":
            raise UnroutableHatModel(
                f"{where} runs on the codex harness but is "
                f"configured with model {ref!r}, whose provider "
                f"{key!r} is not an OpenAI-family route (declare "
                f"`wire: openai-responses` on the provider to route "
                f"it); the codex harness only serves OpenAI-family "
                f"models")


def check_declared_settings(harness: str, ref: str | None, decls: dict | None,
                            env: Mapping[str, str] | None, *,
                            where: str = "the model",
                            anthropic: dict | None = None) -> None:
    """E.3's preflight, for one ref: a codex ref whose provider declares
    `base_url_env`/`token_env` (`decls`) needs both variables set (non-empty)
    in `env`, the environment the hat's child would inherit. Raises
    `UnroutableHatModel` naming the first unset one -- the codex wrapper would
    refuse that dispatch (`codex_gateway_not_configured`), so a run refuses it
    at start and `ralphctl llm test` before it pings. Undeclared names (the
    harness's defaults), any other harness and an empty ref pass, as in 0.42.

    E.6: a claude-code ref that is a key of the `anthropic_compatible` block
    (`anthropic`) needs the block's endpoint and token variables set in `env`;
    a missing one is refused here, never routed to the subscription."""
    from .providers import declared_env_names, provider_of
    if harness == "claude-code" and ref and anthropic_endpoint_model(anthropic, ref):
        for name in (anthropic["baseUrlEnv"], anthropic["tokenEnv"]):
            if not (env or {}).get(name):
                raise UnroutableHatModel(
                    f"{where} runs on the claude-code harness with model {ref!r}, "
                    f"which the profile's anthropic_compatible block routes to its "
                    f"endpoint, and {name} is not set; it does not fall back to "
                    f"the subscription ({ENDPOINT_NOT_CONFIGURED})")
        return
    if harness != "codex" or not ref:
        return
    for name in declared_env_names(decls, ref):
        if name and not (env or {}).get(name):
            raise UnroutableHatModel(
                f"{where} runs on the codex harness with model {ref!r}, "
                f"whose provider {provider_of(ref)!r} declares the variable "
                f"{name}, and {name} is not set; the codex harness does not "
                f"start without it (codex_gateway_not_configured)")


def check_hat_routes(cfg, *, home: Path,
                     builtin_providers: Iterable[str] = (),
                     env: Mapping[str, str] | None = None) -> None:
    """Task 009 (PRD requirement D, #60 pillar 4), widened by task 005
    (#68) to every configured tier rung, not just each hat's plain
    `model_for` answer: before iteration 1, resolve every
    `config.MODEL_HATS` entry's plain ref (`cfg.model_for(hat)`, unchanged
    from task 009) AND every explicit `cfg.model_tiers[hat][tier]` rung a
    job.yaml/CLI actually configured, and check each ref's provider key
    against `provider_keys()` -- read from this profile's own
    `~/.pi/agent/models.json`, never a live gateway call, so this check
    adds no network dependency to `start`. Raises `UnroutableHatModel`
    naming the FIRST such rung (plain per-hat refs first in `MODEL_HATS`
    order, then each hat's own tier table in job.yaml's declared order)
    whose ref names an undeclared provider -- the hat, the tier (omitted
    for a plain per-hat ref, which has no tier of its own), the ref
    itself, and the provider keys that ARE available -- so a typo in one
    hat's `model_tiers` table surfaces at start, not three hours in on
    that hat's first dispatch at that tier.

    A `None` ref (`model_for`'s own documented "pi's own default model"
    sentinel) is never checked -- there is no explicit ref to resolve. An
    EMPTY `provider_keys()` (no `models.json`, or one with no `providers`
    object at all) is treated as "this profile hasn't declared anything
    yet" and skips the whole check, rather than failing every explicit ref
    in a dev container or test fixture that never placed a models.json at
    all -- a real `start` always places one (docs/llm-profiles.md's `host`
    profile at minimum copies the host's own), so a real per-hat table
    never hits this branch.

    Only rungs a job.yaml/CLI ACTUALLY named in `model_tiers` are walked
    here -- an unconfigured tier already repeats the exact same ref the
    plain per-hat loop below just checked, so re-deriving `tiers.
    default_host_map`'s full widened ladder (every hat's every tier,
    including ones nothing configured) would only recheck refs already
    covered, at the cost of a second call site into a function this
    module deliberately leaves to `loop.py` alone (see `_tier_leaf_ref`
    above).

    E.3: a codex hat's ref is OpenAI-family when its provider declares
    `wire: openai-responses` (`cfg.provider_decls`, read from the run's
    persisted `llm-wiring.json`), and by the `"openai"` substring otherwise.
    With `env` (the environment a hat's child inherits), a codex rung whose
    provider declares `base_url_env`/`token_env` also needs both set there
    (`check_declared_settings`); `None` skips that preflight.

    E.6: a claude-code hat or rung whose ref is a key of the profile's
    `anthropic_compatible` `models` (`cfg.anthropic_compatible`) is routable,
    and with `env` its endpoint and token variables must be set; every other
    claude-code ref still has to be `anthropic/*`.

    `home` is required and keyword-only -- no ambient `$HOME` fallback --
    same refusal as `provider_keys()` itself (a caller that omits it gets
    a `TypeError` before `provider_keys()` ever reads a filesystem path).
    """
    from .config import MODEL_HATS
    decls = getattr(cfg, "provider_decls", None) or {}
    anthropic = getattr(cfg, "anthropic_compatible", None) or {}
    available = provider_keys(home=home)
    builtin = set(builtin_providers)
    # With nothing declared (no models.json providers, no builtins) the pi
    # rungs are skipped, as before; a claude-code rung is checked regardless.
    pi_checked = bool(available) or bool(builtin)
    routable = sorted(set(available) | builtin)

    def _check(hat: str, tier: str | None, ref: str | None) -> None:
        if not ref:
            return
        key = _provider_key(ref)
        where = f"hat {hat!r}" + (f" tier {tier!r}" if tier else "")
        harness = cfg.harness_for(hat)
        if harness in ("claude-code", "codex"):
            check_ref_route(harness, ref, decls, where=where, anthropic=anthropic)
            if env is not None:
                check_declared_settings(harness, ref, decls, env, where=where,
                                        anthropic=anthropic)
            return
        if pi_checked and key not in routable:
            raise UnroutableHatModel(
                f"{where} is configured with model {ref!r}, whose "
                f"provider {key!r} is not one of the providers this "
                f"profile declares ({', '.join(routable)})")

    for hat in MODEL_HATS:
        _check(hat, None, cfg.model_for(hat))

    raw_table = cfg.model_tiers if isinstance(cfg.model_tiers, dict) else {}
    for hat in MODEL_HATS:
        tier_table = raw_table.get(hat)
        if not isinstance(tier_table, dict):
            continue
        fallback_ref = cfg.model_for(hat)
        for tier, leaf in tier_table.items():
            _check(hat, tier, _tier_leaf_ref(leaf, fallback_ref))


def read_builtin_providers(config_dir: Path) -> list[str]:
    """The profile's `builtin_providers` as persisted in `llm-wiring.json`
    (`builtinProviders`), read inside `privsep.root_for_write()` like the
    other 0600 host-owned config files. `[]` when the file or key is
    absent or malformed."""
    from . import privsep
    path = Path(config_dir) / "llm-wiring.json"
    try:
        with privsep.root_for_write():
            doc = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    names = doc.get("builtinProviders") if isinstance(doc, dict) else None
    if not isinstance(names, list):
        return []
    return [n for n in names if isinstance(n, str) and n]


def current_env() -> dict[str, str]:
    """The env overrides from the last `PUT /config/llm`, if any (`{}`
    otherwise). Read fresh every call so a mid-run rotation is picked up by
    the very next iteration -- no container restart needed."""
    p = _env_path()
    if not p.exists():
        return {}
    try:
        doc = json.loads(p.read_text())
    except (json.JSONDecodeError, OSError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _deep_merge(dest: dict, fragment: dict) -> dict:
    for k, v in fragment.items():
        if isinstance(v, dict) and isinstance(dest.get(k), dict):
            _deep_merge(dest[k], v)
        else:
            dest[k] = v
    return dest


def apply_llm(env: dict | None, pi_fragment: dict | None, *, home: Path) -> None:
    """Apply a `PUT /config/llm` body.

    `env` (when not `None`) *replaces* the whole env-override set (matches
    the API's documented "replaces the LLM endpoint configuration"
    semantics). `pi_fragment` (when not `None`) is deep-merged into
    `~/.pi/agent/models.json` -- pi's own provider/model config file -- so
    an operator rotating one provider's key doesn't wipe out the rest of
    the config a profile placed there at container start.

    Values never land anywhere host-visible: `env.json` lives under the
    container-local overlay, and `models.json` lives under `$HOME`, neither
    of which is the run dir or `/config`.

    `home` is required and keyword-only (task 006): the caller (`engine/
    api.py`'s `put_llm`) already computes `skills.ambient_home()` for this
    same reason `place_skills`/`place_creds` do, so this function states
    where its home comes from instead of resolving `$HOME` again itself.
    """
    if env is not None:
        env_path = _env_path()
        env_path.parent.mkdir(parents=True, exist_ok=True)
        env_path.write_text(json.dumps(env))
        os.chmod(env_path, 0o600)

    if pi_fragment:
        agent_dir = pi_agent_dir(home)
        agent_dir.mkdir(parents=True, exist_ok=True)
        models_path = agent_dir / "models.json"
        doc = {}
        if models_path.exists():
            try:
                doc = json.loads(models_path.read_text()) or {}
            except (json.JSONDecodeError, OSError):
                doc = {}
        _deep_merge(doc, pi_fragment)
        models_path.write_text(json.dumps(doc, indent=1))
        os.chmod(models_path, 0o600)
