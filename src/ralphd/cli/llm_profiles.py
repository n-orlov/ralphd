"""Named LLM profile loading + host-side resolution (PRD req 13).

See docs/llm-profiles.md for the format. `ralphctl start --llm <name>`
resolves a profile file *once*, on the host, before the container starts;
this module implements exactly that resolution (the two built-ins, `host`
and `none`, are handled directly in `main.py` and never touch this module).

Profiles live at `<registry>/llm-profiles/<name>.yaml` (default registry:
`~/.ralphd`, overridable via `RALPHD_REGISTRY` like everything else in this
CLI).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import yaml

from ..engine.config import (
    BILLING_BASES,
    BILLING_LABEL_CONTROL_RE,
    DEFAULT_BILLING_BASIS,
    HARNESS_REFUSED_BASES,
    HARNESSES,
    PRICE_STRATEGIES,
    endpoint_basis,
    forced_basis,
    normalize_price_strategy,
)
from ..engine.redact import MASK
from ..engine import providers as providers_mod

_REF_RE = re.compile(r"^\$\{(env|file|cmd):(.*)\}$", re.DOTALL)

# Placeholder printed by `ralphctl llm show` in place of any value that came
# from the `env:` block or from a `${env:}`/`${file:}`/`${cmd:}` reference
# inside `pi:` -- never the literal secret. Re-exported from
# `engine.redact.MASK` (task 021, #18.2): the redacted `job.yaml` a run-document
# surface prints masks values with the same word, and one spelling of "there is
# a secret here" is the point.


class ProfileError(Exception):
    """Missing profile file, malformed YAML, or an unresolvable
    ``${env:}``/``${file:}``/``${cmd:}`` reference. Always carries a
    human-readable diagnostic naming the profile and the offending key."""


class HeaderError(Exception):
    """A malformed ``--llm-header`` spec (no ``Name: value``/``Name=value``
    separator found, or an empty name) or an unresolvable
    ``${env:}``/``${file:}``/``${cmd:}`` reference inside a header's value
    (#177). Always carries a human-readable diagnostic naming the header."""


def profiles_dir(reg: Path) -> Path:
    return reg / "llm-profiles"


def profile_path(reg: Path, name: str) -> Path:
    return profiles_dir(reg) / f"{name}.yaml"


def list_profile_names(reg: Path) -> list[str]:
    d = profiles_dir(reg)
    if not d.is_dir():
        return []
    return sorted(p.stem for p in d.glob("*.yaml"))


def load_profile_doc(reg: Path, name: str) -> dict:
    path = profile_path(reg, name)
    if not path.is_file():
        raise ProfileError(
            f"llm profile '{name}' not found (looked for {path}; "
            f"built-in profiles are 'host' and 'none')")
    try:
        doc = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as e:
        raise ProfileError(f"llm profile '{name}': invalid YAML in {path}: {e}") from e
    if not isinstance(doc, dict):
        raise ProfileError(f"llm profile '{name}': {path} must be a YAML mapping")
    return doc


def _resolve_ref(ref: str, combined_env: dict, *, name: str, where: str) -> str:
    """Resolve one whole-string ``${env:...}``/``${file:...}``/``${cmd:...}``
    reference. `combined_env` is host env layered with any of the
    profile's own `env:` entries already resolved earlier."""
    body = ref[2:-1]  # strip leading "${" and trailing "}"
    kind, _, arg = body.partition(":")
    if kind == "env":
        if arg not in combined_env:
            raise ProfileError(
                f"llm profile '{name}': {where} references ${{env:{arg}}} but "
                f"env var '{arg}' is not set (checked the host env and the "
                f"profile's own already-resolved `env:` block)")
        return combined_env[arg]
    if kind == "file":
        p = Path(arg).expanduser()
        try:
            return p.read_text().strip()
        except OSError as e:
            raise ProfileError(
                f"llm profile '{name}': {where} references ${{file:{arg}}} but "
                f"the file could not be read: {e}") from e
    if kind == "cmd":
        res = subprocess.run(["bash", "-lc", arg], capture_output=True, text=True)
        if res.returncode != 0:
            raise ProfileError(
                f"llm profile '{name}': {where} references ${{cmd:{arg}}} which "
                f"exited {res.returncode}: {res.stderr.strip()[:300]}")
        return res.stdout.strip()
    raise ProfileError(
        f"llm profile '{name}': {where} has an unsupported reference form "
        f"'${{{kind}:...}}' (supported: env, file, cmd)")


def _resolve_value(value, combined_env: dict, *, name: str, where: str,
                   ref_paths: set[str] | None = None):
    """Resolve one value (recursively for dicts/lists). When `ref_paths` is
    given, records every dotted `where` path whose value came from a
    ``${env:}``/``${file:}``/``${cmd:}`` reference (as opposed to a literal
    in the YAML) -- used by `resolve_profile(..., redact=True)` to mask only
    genuinely-resolved values, leaving literals like `baseUrl` visible."""
    if isinstance(value, str):
        m = _REF_RE.match(value)
        if m:
            if ref_paths is not None:
                ref_paths.add(where)
            return _resolve_ref(value, combined_env, name=name, where=where)
        return value
    if isinstance(value, dict):
        return {k: _resolve_value(v, combined_env, name=name, where=f"{where}.{k}",
                                  ref_paths=ref_paths)
                for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_value(v, combined_env, name=name, where=f"{where}[{i}]",
                               ref_paths=ref_paths)
                for i, v in enumerate(value)]
    return value


def _mask_ref_paths(value, ref_paths: set[str], where: str):
    """Walk an already-resolved structure, replacing any node whose dotted
    path is in `ref_paths` with `MASK`; everything else (literals) passes
    through unchanged."""
    if where in ref_paths:
        return MASK
    if isinstance(value, dict):
        return {k: _mask_ref_paths(v, ref_paths, f"{where}.{k}") for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_ref_paths(v, ref_paths, f"{where}[{i}]") for i, v in enumerate(value)]
    return value


def expand_mount_host_path(spec: str) -> str:
    """`~`-expand the host side of a `host:container[:ro]` mount spec."""
    parts = spec.split(":", 1)
    if len(parts) != 2:
        return spec
    host, rest = parts
    return f"{Path(host).expanduser()}:{rest}"


def resolve_billing(raw: object, *, label: str, harness: str,
                    default_payer: str,
                    extra_keys: tuple[str, ...] = (),
                    model: str | None = None,
                    anthropic_compatible: dict | None = None) -> dict:
    """Validate a `billing:` mapping (#298) from a profile or the registry.

    Values are literal (never resolved, never masked). Returns
    `{"payer", "basis", **extra keys present}`; raises `ProfileError`
    (`<label>: billing ...`) on a non-mapping, an unknown key, a blank payer
    or one holding a control character, an unknown basis, or a basis that contradicts `HARNESS_FORCED_BASIS` or `HARNESS_REFUSED_BASES`.

    E.6: the forced basis is decided per model. `model` is the profile's
    default model and `anthropic_compatible` its endpoint block; a claude-code
    profile whose default model the block maps bills the block's basis (the
    default when none is given, a different one is refused) instead of
    `subscription`.
    """
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ProfileError(f"{label}: billing: must be a mapping, got {raw!r}")
    allowed = ("payer", "basis", *extra_keys)
    bad = sorted(str(k) for k in raw if k not in allowed)
    if bad:
        raise ProfileError(
            f"{label}: billing: unknown key(s) {', '.join(bad)} "
            f"(allowed: {', '.join(allowed)})")
    out: dict = {}
    for key in ("payer", *extra_keys):
        if key in raw:
            v = raw[key]
            if not isinstance(v, str) or not v.strip():
                raise ProfileError(
                    f"{label}: billing {key}: {v!r} must be a non-blank string")
            if BILLING_LABEL_CONTROL_RE.search(v.strip()):
                raise ProfileError(
                    f"{label}: billing {key}: {v!r} must not contain control "
                    f"characters (a newline would forge a line in the output)")
            out[key] = v.strip()
    basis = None
    if "basis" in raw:
        basis = str(raw["basis"]).strip().lower()
        if basis not in BILLING_BASES:
            raise ProfileError(
                f"{label}: billing basis: {raw['basis']!r} is not one "
                f"of {'|'.join(BILLING_BASES)}")
    endpoint = endpoint_basis(anthropic_compatible, harness, model)
    forced = forced_basis(harness, model, anthropic_compatible)
    if endpoint and basis is not None and basis != endpoint:
        raise ProfileError(
            f"{label}: billing basis: {basis!r} contradicts the model "
            f"{model!r}, which runs on the Anthropic-compatible endpoint "
            f"and bills {endpoint!r}")
    if forced and basis is not None and basis != forced:
        raise ProfileError(
            f"{label}: billing basis: {basis!r} contradicts harness "
            f"{harness!r}, which always bills {forced!r}")
    if basis is not None and basis in HARNESS_REFUSED_BASES.get(harness, ()):
        raise ProfileError(
            f"{label}: billing basis: {basis!r} contradicts harness "
            f"{harness!r}, which bills {DEFAULT_BILLING_BASIS!r} and never "
            f"{basis!r}")
    payer = out.pop("payer", None)
    return {"payer": payer or default_payer,
            "basis": basis or forced or endpoint or DEFAULT_BILLING_BASIS,
            **out}


def resolve_profile(name: str, reg: Path, host_env: dict | None = None, *,
                    redact: bool = False,
                    header_ref_names: set[str] | None = None) -> dict:
    """Load and fully resolve a named profile.

    Returns ``{"description", "model", "fast_model", "price_strategy",
    "harness", "billing", "env", "mounts", "pi"}`` where `env` is a `str -> str` dict of
    fully-resolved values,
    `mounts` is a list of `host:container[:ro]` strings (host side
    `~`-expanded), and `pi` is the resolved `pi:` fragment (or `None`).

    Raises `ProfileError` (with a diagnostic naming the profile and the
    exact key/reference) on a missing file, malformed YAML, or any
    unresolvable `${env:}`/`${file:}`/`${cmd:}` reference. Resolves each
    reference exactly once, including when `redact=True` -- resolution
    still happens in full (so a broken reference is still caught and
    reported, and later refs can still depend on earlier `env:` entries),
    only the *returned* values are replaced with `MASK`.

    `redact=True` (used by `ralphctl llm show`) masks every `env` value
    unconditionally (env vars are assumed sensitive) and masks only the
    `pi:` fields that were actually filled in from a
    `${env:}`/`${file:}`/`${cmd:}` reference -- literal `pi:` fields such as
    `baseUrl` or a model id stay visible so the resolved shape is still
    useful for diagnosis. `mounts` (host paths) are never masked.

    A top-level `headers:` map (#177) is merged into the `headers:` map of
    EVERY provider under the resolved `pi:` fragment's `providers` --
    weaker than that provider's own `headers:` map (a same-named header
    there wins; any other top-level header is still added). Resolves the
    same three reference forms as `env:`, and a header value that came from
    a reference is masked under `redact=True` exactly like a `pi:` field is.

    `header_ref_names`, when given (task 010, requirement D.1), is a set
    this call ADDS to (never clears) with every header NAME -- top-level
    `headers:` shorthand or a provider's own `pi.providers.<p>.headers:`
    entry -- whose CURRENT value came from a `${env:}`/`${file:}`/
    `${cmd:}` reference rather than a literal in the YAML, over the
    RESOLVED `pi:` fragment this call returns (so it names exactly the
    headers `profile_effective_headers` on that same fragment would need
    masked). The caller (`cli.main.cmd_start`/`cmd_resume`) folds this into
    the same `--llm-header` ref-name set so a profile-provided header
    renders `***` on `status`/the hub/`job.yaml` exactly like a
    reference-derived flag value already does -- never a literal display of
    a resolved secret.
    """
    doc = load_profile_doc(reg, name)
    price_strategy = doc.get("price_strategy")
    if price_strategy is not None and \
            normalize_price_strategy(price_strategy) != str(price_strategy).strip().lower():
        raise ProfileError(
            f"llm profile '{name}': price_strategy: {price_strategy!r} is not one "
            f"of {'|'.join(PRICE_STRATEGIES)}")
    harness = doc.get("harness")
    if harness is None:
        harness = "pi"
    if harness not in HARNESSES:
        raise ProfileError(
            f"llm profile '{name}': harness: {harness!r} is not one "
            f"of {'|'.join(HARNESSES)}")
    # E.6: `anthropic_compatible:` -- names, a billing basis and a model map,
    # all literal; read before billing, which is decided per model.
    try:
        anthropic_compatible = providers_mod.parse_anthropic_compatible(
            name, doc.get("anthropic_compatible"))
    except providers_mod.ProviderDeclarationError as e:
        raise ProfileError(str(e)) from None
    # #298: who pays -- literal values, so never resolved and never masked.
    billing = resolve_billing(
        doc.get("billing"), label=f"llm profile '{name}'", harness=harness,
        default_payer=name, model=doc.get("model"),
        anthropic_compatible=anthropic_compatible)
    builtin_providers = doc.get("builtin_providers")
    if builtin_providers is None:
        builtin_providers = []
    if (not isinstance(builtin_providers, list)
            or not all(isinstance(x, str) and x for x in builtin_providers)):
        raise ProfileError(
            f"llm profile '{name}': builtin_providers: must be a list of "
            f"provider names (strings)")
    combined = dict(host_env if host_env is not None else os.environ)
    resolved_env: dict[str, str] = {}
    env_section = doc.get("env") or {}
    if not isinstance(env_section, dict):
        raise ProfileError(f"llm profile '{name}': `env:` must be a mapping")
    for k, v in env_section.items():
        val = _resolve_value(v, combined, name=name, where=f"env.{k}")
        resolved_env[k] = MASK if redact else str(val)
        combined[k] = str(val)  # later env/pi/mounts entries may reference it

    mounts: list[str] = []
    for i, m in enumerate(doc.get("mounts") or []):
        resolved = _resolve_value(m, combined, name=name, where=f"mounts[{i}]")
        mounts.append(expand_mount_host_path(str(resolved)))

    # Top-level `headers:` shorthand (#177): a profile-wide map applied to
    # EVERY provider under this profile's own `pi.providers`, weaker than
    # each provider's own `headers:` map (see the merge below -- the
    # provider's own map wins a same name, any other top-level header is
    # still added). Resolved the same way `env:` is, with its own ref-path
    # tracking so `redact=True` masks exactly the header values that came
    # from a reference.
    headers_section = doc.get("headers") or {}
    if not isinstance(headers_section, dict):
        raise ProfileError(f"llm profile '{name}': `headers:` must be a mapping")
    header_ref_paths: set[str] = set()
    top_level_headers = {
        k: str(_resolve_value(v, combined, name=name, where=f"headers.{k}",
                              ref_paths=header_ref_paths))
        for k, v in headers_section.items()
    }

    pi_fragment = doc.get("pi")
    provider_decls: dict = {}
    if pi_fragment is not None:
        if not isinstance(pi_fragment, dict):
            raise ProfileError(f"llm profile '{name}': `pi:` must be a mapping")
        ref_paths: set[str] = set()
        pi_fragment = _resolve_value(pi_fragment, combined, name=name, where="pi",
                                     ref_paths=ref_paths)
        # E.3: `wire` / `base_url_env` / `token_env` on a provider block are
        # ralphd's, not pi's: validated here, carried in `provider_decls`,
        # and removed from the fragment pi reads.
        try:
            pi_fragment, provider_decls = providers_mod.resolve_declarations(
                name, pi_fragment)
        except providers_mod.ProviderDeclarationError as e:
            raise ProfileError(str(e)) from None
        if top_level_headers:
            providers = pi_fragment.get("providers")
            if isinstance(providers, dict):
                for pname, pcfg in providers.items():
                    if not isinstance(pcfg, dict):
                        continue
                    existing = pcfg.get("headers") or {}
                    pcfg["headers"] = {**top_level_headers, **existing}
                    for hname in top_level_headers:
                        if hname not in existing and f"headers.{hname}" in header_ref_paths:
                            ref_paths.add(f"pi.providers.{pname}.headers.{hname}")
        # Task 010 (D.1): every header NAME actually landing on a provider
        # (top-level shorthand merged in above, or the provider's own
        # `headers:` entry) whose value came from a reference -- named
        # regardless of `redact`, so a caller building the SEPARATE
        # wiring-file record (never masked at this layer; `MASK` is only
        # ever substituted at the display readers) still knows which
        # names to mark ref-derived there.
        if header_ref_names is not None:
            providers = pi_fragment.get("providers")
            if isinstance(providers, dict):
                for pname, pcfg in providers.items():
                    if not isinstance(pcfg, dict):
                        continue
                    for hname in (pcfg.get("headers") or {}):
                        if f"pi.providers.{pname}.headers.{hname}" in ref_paths:
                            header_ref_names.add(hname)
        if redact:
            pi_fragment = _mask_ref_paths(pi_fragment, ref_paths, "pi")

    # E.3: the profile's own top-level `providers.<name>` block is the other
    # supported spelling of the same three keys (`pi.providers.<name>` above).
    # A `provider_decls` key in the YAML is NOT an input: that is the name of the
    # resolved mapping this function returns, and the loader never reads it.
    # Only the blocks that declare one of the three keys are resolved; every
    # other entry of the map is ignored unread, as in 0.42.
    try:
        top_decls = providers_mod.resolve_profile_providers(
            name, doc.get("providers"),
            lambda pname, block: _resolve_value(
                block, combined, name=name, where=f"providers.{pname}"))
        provider_decls = providers_mod.merge_declarations(
            name, provider_decls, top_decls)
    except providers_mod.ProviderDeclarationError as e:
        raise ProfileError(str(e)) from None

    # E.5: `models.<ref>.effort_map` -- literal strings, validated here.
    try:
        model_settings = providers_mod.parse_model_settings(name, doc.get("models"))
    except providers_mod.ProviderDeclarationError as e:
        raise ProfileError(str(e)) from None

    # E.6: the block's variable names may not collide with a provider's.
    try:
        taken = {n for d in provider_decls.values()
                 for n in (d.get("baseUrlEnv"), d.get("tokenEnv")) if n}
        clash = sorted({anthropic_compatible.get("baseUrlEnv"),
                        anthropic_compatible.get("tokenEnv")} & taken)
        if clash:
            raise providers_mod.ProviderDeclarationError(
                f"llm profile '{name}': anthropic_compatible: {', '.join(clash)}: "
                f"already declared by a provider block; use different variables")
    except providers_mod.ProviderDeclarationError as e:
        raise ProfileError(str(e)) from None

    return {
        "description": doc.get("description"),
        "model": doc.get("model"),
        "fast_model": doc.get("fast_model"),
        # Task 010 (#14): a gateway profile knows which rate table can price
        # its routes, so the profile is where that belongs -- `ralphctl start`
        # inlines it into job.yaml unless an explicit --price-strategy (or a
        # template/registry default) already decided.
        "price_strategy": price_strategy,
        "harness": harness,
        "billing": billing,
        "builtin_providers": list(builtin_providers),
        "provider_decls": provider_decls,
        "model_settings": model_settings,
        "anthropic_compatible": anthropic_compatible,
        "env": resolved_env,
        "mounts": mounts,
        "pi": pi_fragment,
    }


# ---------------------------------------------------------- --llm-header (#177)
#
# `ralphctl start --llm-header 'Name: value'` (repeatable; `Name=value` also
# accepted) sets that header on every provider of the run's resolved pi
# config -- both a named profile's `pi.providers` and the `--llm host`
# copied `models.json` -- merged over any header the provider already
# carries so the flag wins on a same-named header and other headers are
# kept. Values accept the same `${env:}`/`${file:}`/`${cmd:}` resolution
# syntax as a profile's own `env:`/`pi:` values, resolved on the host.

def parse_header_spec(spec: str) -> tuple[str, str]:
    """Parse one `--llm-header` argument into `(name, raw_value)`.

    Accepts `Name: value` (a single leading space after the colon is
    stripped, matching ordinary HTTP header notation) and `Name=value`.
    The separator is whichever of `:`/`=` occurs FIRST in the string, so a
    `Name=http://example.com` value (which itself contains a `:`) still
    splits on the intended `=`. Raises `HeaderError` when neither
    separator is present or the name is empty -- the caller's malformed-
    value refusal.
    """
    idx_colon = spec.find(":")
    idx_eq = spec.find("=")
    candidates = [i for i in (idx_colon, idx_eq) if i != -1]
    if not candidates:
        raise HeaderError(
            f"--llm-header {spec!r} is not 'Name: value' or 'Name=value' "
            f"(no ':' or '=' found)")
    idx = min(candidates)
    name, value = spec[:idx], spec[idx + 1:]
    if idx == idx_colon:
        value = value[1:] if value.startswith(" ") else value
    name = name.strip()
    if not name:
        raise HeaderError(f"--llm-header {spec!r}: empty header name")
    return name, value


def _resolve_header_ref(ref: str, combined_env: dict, *, header_name: str) -> str:
    """Resolve one whole-string ``${env:...}``/``${file:...}``/``${cmd:...}``
    reference for a `--llm-header` value -- the same three kinds
    `resolve_profile` supports, with a diagnostic naming the header rather
    than a profile (a header is not scoped to one)."""
    body = ref[2:-1]
    kind, _, arg = body.partition(":")
    if kind == "env":
        if arg not in combined_env:
            raise HeaderError(
                f"--llm-header '{header_name}': references ${{env:{arg}}} but "
                f"env var '{arg}' is not set")
        return combined_env[arg]
    if kind == "file":
        p = Path(arg).expanduser()
        try:
            return p.read_text().strip()
        except OSError as e:
            raise HeaderError(
                f"--llm-header '{header_name}': references ${{file:{arg}}} but "
                f"the file could not be read: {e}") from e
    if kind == "cmd":
        res = subprocess.run(["bash", "-lc", arg], capture_output=True, text=True)
        if res.returncode != 0:
            raise HeaderError(
                f"--llm-header '{header_name}': references ${{cmd:{arg}}} which "
                f"exited {res.returncode}: {res.stderr.strip()[:300]}")
        return res.stdout.strip()
    raise HeaderError(
        f"--llm-header '{header_name}': has an unsupported reference form "
        f"'${{{kind}:...}}' (supported: env, file, cmd)")


def resolve_header_specs(specs: list[str], host_env: dict | None = None, *,
                         ref_names: set[str] | None = None) -> dict[str, str]:
    """Parse + resolve a list of `--llm-header` specs into a `name ->
    value` dict, in argument order (a later spec for the same name wins,
    the same last-one-wins rule the flag's own repeatability implies).
    Raises `HeaderError` on a malformed spec or an unresolvable reference.

    `ref_names`, when given, is a set this call populates/corrects in place
    with exactly the header NAMES whose CURRENT (last-one-wins) value came
    from a `${env:}`/`${file:}`/`${cmd:}` reference rather than a literal --
    the same `_mask_ref_paths`-style bookkeeping `_resolve_value` does for a
    profile's own fields (#177). A later literal spec for a name already in
    the set removes it (a later spec overwrites, never merges), matching
    `out`'s own last-one-wins rule -- used by `ralphctl llm show`/`status`/
    the redacted `job.yaml`/the hub run header to mask exactly the
    ref-derived values (`MASK`) while leaving literal header values (a
    plain ticket id) visible.
    """
    combined = dict(host_env if host_env is not None else os.environ)
    out: dict[str, str] = {}
    for spec in specs:
        name, raw_value = parse_header_spec(spec)
        m = _REF_RE.match(raw_value)
        out[name] = (_resolve_header_ref(raw_value, combined, header_name=name)
                     if m else raw_value)
        if ref_names is not None:
            if m:
                ref_names.add(name)
            else:
                ref_names.discard(name)
    return out


def read_llm_wiring_headers(cdir: Path) -> dict[str, str]:
    """The display-ready `--llm-header` map for a run's config dir (#177):
    the `headers`/`headerRefNames` pair `cli.main._write_llm_wiring`
    persists in `<cdir>/llm-wiring.json`, with every ref-derived value
    already replaced by `MASK` and every literal value left visible -- the
    ONE reader `ralphctl status`, the hub's run header (`ui_server.
    run_detail`) and the redacted `job.yaml` view all use, so a header's
    redaction cannot read differently on one surface than another.

    Empty for a run with no `--llm-header`/`headers:` wiring at all (no
    file, an unparseable file, or a file recorded before this field
    existed) -- the same "absent, not a crash" discipline every other
    optional wiring field in this module follows.

    PROVENANCE-UNKNOWN FILES ARE MASKED WHOLESALE (task 047 re-take). A
    `headerRefNames` key is written whenever `headers` is non-empty, even
    when every value is a literal (then it is an empty list) -- so its
    ABSENCE beside a non-empty `headers` map means the file was written
    before task 047 (a task-045-era run), when a `${env:}`/`${file:}`/
    `${cmd:}` header was RESOLVED into `headers` with nothing recording
    that it had been a reference. Displaying those raw would publish the
    resolved secret itself on `status`/the hub/`job.yaml`; "literal" is a
    guess this reader is not entitled to make, so every value of such a
    file renders as `MASK`. The name is still shown -- the point of the
    surface is that the header EXISTS -- and a `resume --llm-header` for
    that name records real provenance again (`cli.main._read_llm_wiring`
    reports every name of such a file ref-derived for exactly that reason).
    """
    path = cdir / "llm-wiring.json"
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(doc, dict):
        return {}
    headers = doc.get("headers")
    if not isinstance(headers, dict):
        return {}
    recorded = doc.get("headerRefNames")
    if recorded is None:
        return {name: MASK for name in headers}
    ref_names = set(recorded)
    return {name: (MASK if name in ref_names else value)
            for name, value in headers.items()}


def profile_effective_headers(pi_fragment: dict | None) -> dict[str, str]:
    """The flat `name -> value` header map a resolved profile's `pi:`
    fragment actually applies to at least one provider (task 010, #14,
    requirement D.1) -- every provider's `headers:` map (already the
    top-level `headers:` shorthand merged under the provider's own
    same-named override, `resolve_profile`'s own job) folded into one
    dict, a later provider's value for a name winning over an earlier
    provider's.

    Used with NO `--llm-header` flag at all: the flag/template path
    already records itself into the wiring map via `resolve_header_specs`;
    this is the same recording for a profile-only header so it is visible
    on `status`/the hub/the redacted `job.yaml` too, not only effective in
    the container's own `pi/models.json`.

    A flat map cannot represent two providers disagreeing on the same
    header NAME's value -- out of scope here (requirement D.4 is about a
    provider's own header overriding the top-level shorthand, not one
    provider's value against another's); this call is only ever fed a
    single provider's or several *agreeing* providers' resolved fragment.
    """
    merged: dict[str, str] = {}
    if isinstance(pi_fragment, dict):
        providers = pi_fragment.get("providers")
        if isinstance(providers, dict):
            for pcfg in providers.values():
                if isinstance(pcfg, dict):
                    hdrs = pcfg.get("headers")
                    if isinstance(hdrs, dict):
                        merged.update(hdrs)
    return merged


def merge_headers_into_pi_config(pi_doc: dict | None, headers: dict[str, str]) -> dict | None:
    """Merge `headers` into the `headers:` map of EVERY provider under
    `pi_doc["providers"]`, in place, and return `pi_doc` -- the flag wins on
    a same-named header, any other header the provider already carries is
    kept. A no-op (returns `pi_doc` unchanged) when `headers` is empty or
    `pi_doc` carries no `providers` map (nothing to merge into: `--llm
    none`, or a profile/host models.json with no providers).
    """
    if not headers or not isinstance(pi_doc, dict):
        return pi_doc
    providers = pi_doc.get("providers")
    if not isinstance(providers, dict):
        return pi_doc
    for _pname, pcfg in providers.items():
        if not isinstance(pcfg, dict):
            continue
        existing = pcfg.get("headers") or {}
        pcfg["headers"] = {**existing, **headers}
    return pi_doc
