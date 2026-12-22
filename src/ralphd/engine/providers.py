"""Provider declarations an LLM profile may carry (E.3).

A profile's `pi.providers.<name>` block, or the same-named block under the
profile's own top-level `providers:` mapping, may declare, besides what pi reads:

- `wire: openai-responses` -- the provider speaks the OpenAI Responses wire,
  whatever its ref is spelled like (the `"openai"` substring in a ref stays
  the fallback for a provider that declares nothing);
- `base_url_env` and `token_env` -- the NAMES of the environment variables
  that hold the endpoint and the bearer token the codex harness uses for this
  provider (`BASE_URL_ENV`/`TOKEN_ENV` of `harness/codex.py` otherwise).

`resolve_declarations` validates and extracts them on the host when a profile
resolves; `ralphctl` persists the result in the run's `llm-wiring.json` under
`providers` (camelCase keys: `wire`, `baseUrlEnv`, `tokenEnv`), and the engine,
the runners and `llm test` read it back through `read_declarations`, so a
`resume` routes exactly like the `start` did. Values are names only -- never a
secret. A run without declarations has no `providers` key and nothing changes.

A profile's top-level `models.<ref>` mapping (E.5) may give a model entry an
`effort_map`: ralphd's thinking levels (`THINKING_LEVELS`) to the strings that
model's provider accepts. It is persisted under `models` (`{ref: {effortMap}}`)
and `effort_map_for` reads the map of the model a dispatch actually uses.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

WIRE_OPENAI_RESPONSES = "openai-responses"
WIRES = (WIRE_OPENAI_RESPONSES,)

# Matched with `fullmatch` only: a `$` anchor would accept a trailing newline.
ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# Names ralphd (or the child CLIs it runs) own: a declaration may not point the
# endpoint or token at one of them.
RESERVED_ENV_NAMES = frozenset({
    "PATH", "HOME", "USER", "SHELL", "PWD", "LANG", "TERM", "TMPDIR",
    "CODEX_HOME", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR",
    "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY",
    "GITHUB_TOKEN", "GH_TOKEN",
})
RESERVED_ENV_PREFIXES = ("RALPHD_",)

WIRING_KEY = "providers"


class ProviderDeclarationError(ValueError):
    """A provider block's declaration is invalid; the message names it."""


def _check_env_name(where: str, key: str, value: object) -> str:
    if not isinstance(value, str) or not ENV_NAME_RE.fullmatch(value):
        raise ProviderDeclarationError(
            f"{where}: {key}: {value!r} is not a valid environment variable name")
    if value in RESERVED_ENV_NAMES or value.startswith(RESERVED_ENV_PREFIXES):
        raise ProviderDeclarationError(
            f"{where}: {key}: {value!r} is a name ralphd reserves")
    return value


def parse_block(where: str, block: dict) -> dict[str, str]:
    """The declaration in one provider block, `{}` when it declares none.
    Keys of the result: `wire`, `baseUrlEnv`, `tokenEnv` (present ones only)."""
    out: dict[str, str] = {}
    if "wire" in block:
        wire = block["wire"]
        if wire not in WIRES:
            raise ProviderDeclarationError(
                f"{where}: wire: {wire!r} is not one of {'|'.join(WIRES)}")
        out["wire"] = wire
    for key, field in (("base_url_env", "baseUrlEnv"), ("token_env", "tokenEnv")):
        if key in block:
            out[field] = _check_env_name(where, key, block[key])
    if "baseUrlEnv" in out and out.get("baseUrlEnv") == out.get("tokenEnv"):
        raise ProviderDeclarationError(
            f"{where}: base_url_env and token_env must name different variables")
    return out


DECLARATION_KEYS = ("wire", "base_url_env", "token_env")


def resolve_declarations(name: str, pi_fragment: object) -> tuple[object, dict[str, dict]]:
    """Split a profile's `pi:` fragment into (the fragment pi reads, the
    declarations). The declaration keys are removed from the provider blocks
    (pi never sees them). Raises `ProviderDeclarationError` for an invalid one."""
    if not isinstance(pi_fragment, dict):
        return pi_fragment, {}
    providers = pi_fragment.get("providers")
    if not isinstance(providers, dict):
        return pi_fragment, {}
    decls: dict[str, dict] = {}
    cleaned: dict = {}
    for pname, block in providers.items():
        if not isinstance(block, dict) or not any(k in block for k in DECLARATION_KEYS):
            cleaned[pname] = block
            continue
        decl = parse_block(f"llm profile '{name}': pi.providers.{pname}", block)
        cleaned[pname] = {k: v for k, v in block.items() if k not in DECLARATION_KEYS}
        if decl:
            decls[str(pname)] = decl
    return {**pi_fragment, "providers": cleaned}, decls


def resolve_profile_providers(name: str, raw: object, resolve=None) -> dict[str, dict]:
    """The declarations in a profile's own top-level `providers:` mapping (the
    other supported spelling of `pi.providers.<name>`'s three keys), as
    `{provider: {wire?, baseUrlEnv?, tokenEnv?}}`.

    Only a block that declares one of the three keys is read at all. Anything
    else under `providers:` -- a block with none of them, a block that is not a
    mapping, or a `providers:` value that is not a mapping -- declares nothing
    and is left exactly as 0.42 left it: never validated and never resolved, so
    an unresolvable `${env:}`/`${file:}`/`${cmd:}` reference in it cannot fail
    the profile and a `${cmd:}` in it never runs. `resolve(pname, block)`
    resolves the references of one declaring block (the caller's resolver; the
    identity when omitted), and is called only after that block's keys are
    checked. A declaring block carries nothing else: the rest of a provider
    (its `baseUrl`, `models`, ...) is pi's and stays under `pi.providers`."""
    if not isinstance(raw, dict):
        return {}
    decls: dict[str, dict] = {}
    for pname, block in raw.items():
        if not isinstance(block, dict) or not any(k in block for k in DECLARATION_KEYS):
            continue
        where = f"llm profile '{name}': providers.{pname}"
        extra = sorted(str(k) for k in block if k not in DECLARATION_KEYS)
        if extra:
            raise ProviderDeclarationError(
                f"{where}: {', '.join(extra)}: not a provider declaration key "
                f"(only {', '.join(DECLARATION_KEYS)} go here; pi's own provider "
                f"settings belong under pi.providers.{pname})")
        if resolve is not None:
            block = resolve(str(pname), block)
        decl = parse_block(where, block)
        if decl:
            decls[str(pname)] = decl
    return decls


_YAML_KEY = {"baseUrlEnv": "base_url_env", "tokenEnv": "token_env"}


def merge_declarations(name: str, nested: dict[str, dict],
                       top: dict[str, dict]) -> dict[str, dict]:
    """`nested` (from `pi.providers`) and `top` (from `providers`) as one
    mapping. A provider in both has the union of its keys; a key both set to
    different values is an error naming the provider, never a silent winner."""
    merged = {p: dict(d) for p, d in nested.items()}
    for pname, decl in top.items():
        into = merged.setdefault(pname, {})
        for key, value in decl.items():
            if key in into and into[key] != value:
                raise ProviderDeclarationError(
                    f"llm profile '{name}': provider {pname!r}: "
                    f"{_YAML_KEY.get(key, key)} is "
                    f"{into[key]!r} under pi.providers and {value!r} under "
                    f"providers; declare it once")
            into[key] = value
        if "baseUrlEnv" in into and into["baseUrlEnv"] == into.get("tokenEnv"):
            raise ProviderDeclarationError(
                f"llm profile '{name}': providers.{pname}: base_url_env and "
                f"token_env must name different variables")
    return merged


def wiring_path(config_dir: Path) -> Path:
    return Path(config_dir) / "llm-wiring.json"


def clean_declarations(raw: object) -> dict[str, dict]:
    """`raw` (a persisted `providers` object) as `{provider: {wire?,
    baseUrlEnv?, tokenEnv?}}`, dropping anything malformed."""
    out: dict[str, dict] = {}
    if not isinstance(raw, dict):
        return out
    for pname, decl in raw.items():
        if not isinstance(pname, str) or not isinstance(decl, dict):
            continue
        keep: dict[str, str] = {}
        if decl.get("wire") in WIRES:
            keep["wire"] = decl["wire"]
        for key in ("baseUrlEnv", "tokenEnv"):
            value = decl.get(key)
            if isinstance(value, str) and ENV_NAME_RE.fullmatch(value):
                keep[key] = value
        if keep:
            out[pname] = keep
    return out


def read_declarations(config_dir: Path) -> dict[str, dict]:
    """The declarations persisted in `<config_dir>/llm-wiring.json`, `{}` when
    the file or key is absent or unreadable. Read inside the privsep borrow the
    other 0600 host-owned config files use."""
    from . import privsep
    try:
        with privsep.root_for_write():
            doc = json.loads(wiring_path(config_dir).read_text())
    except (OSError, ValueError):
        return {}
    return clean_declarations(doc.get(WIRING_KEY)) if isinstance(doc, dict) else {}


def provider_of(ref: str | None) -> str | None:
    return ref.split("/", 1)[0] if ref and "/" in ref else None


def declared_wire(decls: dict[str, dict] | None, ref: str | None) -> str | None:
    """The wire `ref`'s provider declares, else None."""
    provider = provider_of(ref)
    if not decls or provider is None:
        return None
    return (decls.get(provider) or {}).get("wire")


def declared_env_names(decls: dict[str, dict] | None, ref: str | None
                       ) -> tuple[str | None, str | None]:
    """(base_url_env, token_env) `ref`'s provider declares, each None when absent."""
    provider = provider_of(ref)
    block = (decls or {}).get(provider) if provider else None
    block = block or {}
    return block.get("baseUrlEnv"), block.get("tokenEnv")


def declared_token_names(decls: dict[str, dict] | None) -> set[str]:
    """Every token variable name any provider declares."""
    return {d["tokenEnv"] for d in (decls or {}).values() if d.get("tokenEnv")}


def other_token_names(decls: dict[str, dict] | None, ref: str | None) -> set[str]:
    """The declared token names `ref`'s hat must NOT see: every declared token
    except the one its own provider declares."""
    _, own = declared_env_names(decls, ref)
    return declared_token_names(decls) - ({own} if own else set())


# -- E.5: per-model effort maps ------------------------------------------------

MODELS_KEY = "models"


def parse_model_settings(name: str, raw: object) -> dict[str, dict]:
    """The settings in a profile's top-level `models:` mapping, as
    `{ref: {"effortMap": {level: provider string}}}`. Only an entry that
    declares `effort_map` is kept; any other key of an entry is not ralphd's
    here and is left alone. Raises `ProviderDeclarationError` for an invalid
    map: not a mapping, a key that is not one of `THINKING_LEVELS`, or a value
    that is not a non-empty string."""
    from .tiers import THINKING_LEVELS
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ProviderDeclarationError(
            f"llm profile '{name}': models: must be a mapping of model ref to entry")
    out: dict[str, dict] = {}
    for ref, entry in raw.items():
        if not isinstance(entry, dict) or "effort_map" not in entry:
            continue
        where = f"llm profile '{name}': models.{ref}.effort_map"
        emap = entry["effort_map"]
        if not isinstance(emap, dict) or not emap:
            raise ProviderDeclarationError(
                f"{where}: must be a non-empty mapping of thinking level to "
                f"the provider's string")
        clean: dict[str, str] = {}
        for level, value in emap.items():
            if level not in THINKING_LEVELS:
                raise ProviderDeclarationError(
                    f"{where}: {level!r} is not one of {'|'.join(THINKING_LEVELS)}")
            if not isinstance(value, str) or not value.strip():
                raise ProviderDeclarationError(
                    f"{where}.{level}: {value!r} is not a non-empty string")
            clean[level] = value.strip()
        out[str(ref)] = {"effortMap": clean}
    return out


def clean_model_settings(raw: object) -> dict[str, dict]:
    """`raw` (a persisted `models` object) as `{ref: {"effortMap": {...}}}`,
    dropping anything malformed."""
    out: dict[str, dict] = {}
    if not isinstance(raw, dict):
        return out
    for ref, entry in raw.items():
        emap = entry.get("effortMap") if isinstance(entry, dict) else None
        if not isinstance(ref, str) or not isinstance(emap, dict):
            continue
        keep = {k: v for k, v in emap.items()
                if isinstance(k, str) and isinstance(v, str) and v}
        if keep:
            out[ref] = {"effortMap": keep}
    return out


def read_model_settings(config_dir: Path) -> dict[str, dict]:
    """The model settings persisted in `<config_dir>/llm-wiring.json`, `{}`
    when the file or key is absent or unreadable (read like `read_declarations`)."""
    from . import privsep
    try:
        with privsep.root_for_write():
            doc = json.loads(wiring_path(config_dir).read_text())
    except (OSError, ValueError):
        return {}
    return clean_model_settings(doc.get(MODELS_KEY)) if isinstance(doc, dict) else {}


def effort_map_for(settings: dict[str, dict] | None, ref: str | None) -> dict[str, str]:
    """The `effort_map` of the model `ref` (the ref a dispatch actually runs
    on), `{}` when it declares none."""
    if not settings or not ref:
        return {}
    return dict((settings.get(ref) or {}).get("effortMap") or {})


def mapped_effort(effort_map: dict[str, str] | None, thinking: str | None,
                  effort: str | None) -> str | None:
    """The provider string `effort_map` gives the bundle's level ("thinking
    wins"), None when there is no map, no level or the level is unmapped."""
    level = thinking or effort
    return (effort_map or {}).get(level) if level else None


# -- E.6: an Anthropic-compatible endpoint for claude-code hats ---------------

ANTHROPIC_COMPATIBLE_KEY = "anthropicCompatible"
# The in-band signature of a claude-code hat routed to an Anthropic-compatible
# endpoint whose endpoint or token variable is not set: the dispatch is
# refused, never sent to the subscription.
ENDPOINT_NOT_CONFIGURED = "claude_code_endpoint_not_configured"
ANTHROPIC_COMPATIBLE_BILLINGS = ("metered", "chargeback")
_ANTHROPIC_COMPATIBLE_KEYS = ("base_url_env", "token_env", "billing", "models")


def parse_anthropic_compatible(name: str, raw: object) -> dict:
    """A profile's optional top-level `anthropic_compatible:` block as
    `{"baseUrlEnv", "tokenEnv", "billing", "models": {ref: endpoint model}}`,
    `{}` when the profile has none.

    `base_url_env` and `token_env` are the NAMES of the variables holding the
    endpoint and its bearer token (valid, distinct, not reserved: the same
    rules a provider declaration follows); `billing` is `metered` or
    `chargeback`; `models` maps ralphd model refs to the model names the
    endpoint knows, and is what decides which claude-code hats use the
    endpoint. Raises `ProviderDeclarationError` naming the profile and key."""
    if raw is None:
        return {}
    where = f"llm profile '{name}': anthropic_compatible"
    if not isinstance(raw, dict):
        raise ProviderDeclarationError(f"{where}: must be a mapping")
    extra = sorted(str(k) for k in raw if k not in _ANTHROPIC_COMPATIBLE_KEYS)
    if extra:
        raise ProviderDeclarationError(
            f"{where}: {', '.join(extra)}: not a key of this block "
            f"(allowed: {', '.join(_ANTHROPIC_COMPATIBLE_KEYS)})")
    missing = [k for k in _ANTHROPIC_COMPATIBLE_KEYS if k not in raw]
    if missing:
        raise ProviderDeclarationError(f"{where}: {', '.join(missing)}: required")
    base = _check_env_name(where, "base_url_env", raw["base_url_env"])
    token = _check_env_name(where, "token_env", raw["token_env"])
    if base == token:
        raise ProviderDeclarationError(
            f"{where}: base_url_env and token_env must name different variables")
    billing = raw["billing"]
    if billing not in ANTHROPIC_COMPATIBLE_BILLINGS:
        raise ProviderDeclarationError(
            f"{where}: billing: {billing!r} is not one of "
            f"{'|'.join(ANTHROPIC_COMPATIBLE_BILLINGS)}")
    models = raw["models"]
    if not isinstance(models, dict) or not models:
        raise ProviderDeclarationError(
            f"{where}: models: must be a non-empty mapping of ralphd model ref "
            f"to the endpoint's model name")
    clean: dict[str, str] = {}
    for ref, endpoint_model in models.items():
        if not isinstance(ref, str) or not ref.strip():
            raise ProviderDeclarationError(
                f"{where}: models: {ref!r} is not a model ref")
        if not isinstance(endpoint_model, str) or not endpoint_model.strip():
            raise ProviderDeclarationError(
                f"{where}: models.{ref}: {endpoint_model!r} is not a non-empty "
                f"string")
        clean[ref.strip()] = endpoint_model.strip()
    return {"baseUrlEnv": base, "tokenEnv": token, "billing": billing,
            "models": clean}


def clean_anthropic_compatible(raw: object) -> dict:
    """`raw` (a persisted `anthropicCompatible` object) as the dict
    `parse_anthropic_compatible` returns, `{}` when anything is malformed
    (a half-read block must never route a hat to an endpoint)."""
    if not isinstance(raw, dict):
        return {}
    base, token = raw.get("baseUrlEnv"), raw.get("tokenEnv")
    models = raw.get("models")
    if (not isinstance(base, str) or not ENV_NAME_RE.fullmatch(base)
            or not isinstance(token, str) or not ENV_NAME_RE.fullmatch(token)
            or base == token
            or raw.get("billing") not in ANTHROPIC_COMPATIBLE_BILLINGS
            or not isinstance(models, dict)):
        return {}
    keep = {k: v for k, v in models.items()
            if isinstance(k, str) and k and isinstance(v, str) and v}
    if not keep:
        return {}
    return {"baseUrlEnv": base, "tokenEnv": token, "billing": raw["billing"],
            "models": keep}


def read_anthropic_compatible(config_dir: Path) -> dict:
    """The block persisted in `<config_dir>/llm-wiring.json`, `{}` when the
    file or key is absent or unreadable (read like `read_declarations`)."""
    from . import privsep
    try:
        with privsep.root_for_write():
            doc = json.loads(wiring_path(config_dir).read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(doc, dict):
        return {}
    return clean_anthropic_compatible(doc.get(ANTHROPIC_COMPATIBLE_KEY))


def anthropic_endpoint_model(block: dict | None, ref: str | None) -> str | None:
    """The endpoint's model name when `ref` (the model a claude-code hat
    resolved to, after tier resolution) is a key of the block's `models`,
    else None: the hat keeps the subscription route."""
    if not block or not ref:
        return None
    return (block.get("models") or {}).get(ref)


def anthropic_token_names(block: dict | None) -> set[str]:
    """The token variable the block declares, as a set (empty without one)."""
    token = (block or {}).get("tokenEnv")
    return {token} if token else set()
