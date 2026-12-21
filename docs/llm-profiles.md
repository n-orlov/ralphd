# LLM Profiles

ralphd delegates all model access to [pi](https://pi.dev), so anything pi supports
is usable: Anthropic, OpenAI, Google, AWS Bedrock, and any OpenAI- or
Anthropic-compatible endpoint via custom provider config (base URL + API key). The
CLI's job is to get the right **env vars, files, and pi config fragments** into the
container. That bundle is an **LLM profile**.

## Profile format

A profile is a YAML file in `~/.ralphd/llm-profiles/<name>.yaml`:

```yaml
# ~/.ralphd/llm-profiles/example.yaml
description: what this points at
model: provider/model-id            # default model for jobs using this profile
fast_model: provider/cheap-model-id # profile's own second model ref (task 006:
                                    # no longer forwarded into a started job's
                                    # job.yaml)
price_strategy: aws                 # optional: none|aws — built-in rate table for
                                    # routes this gateway does not price itself
harness: pi                         # optional: pi|claude-code|codex — agent harness for every
                                    # hat (default pi; see "Claude subscription" below)
billing:                            # optional (#298): who pays for this profile's tokens
  payer: My gateway                 # free-text label [default: the profile name]
  basis: chargeback                 # metered|subscription|chargeback|free [default: metered]
builtin_providers: [anthropic]      # optional: providers pi serves without a models.json
                                    # entry; the start-time route check accepts them
models:                             # optional (E.5): per-model settings
  provider/model-id:
    effort_map: {max: high}         # thinking level -> the provider's string; see
                                    # "Remapping a model's effort levels"

env:                                # env vars set in the container
  SOME_API_KEY: "literal-value"     # literal … # pragma: allowlist secret
  OTHER_KEY: ${env:HOST_VAR}        # … or read from the host env at start time
  THIRD_KEY: ${file:~/.config/thing/key}   # … or read from a host file
  FOURTH_KEY: ${cmd:pass show thing/key}   # … or from a command (e.g. secret manager)

mounts:                             # host paths mounted read-only into the container
  - ~/.aws:/home/agent/.aws:ro

headers:                             # top-level headers shorthand (#177): applied
                                    # to EVERY provider under pi.providers below
  X-Org-Id: acme-corp                # weaker than a provider's own headers: map
                                    # (see the provider entries) -- a same-named
                                    # header there wins, any other one still lands

pi:                                 # merged into the container's pi provider config
  providers:
    my-gateway:
      baseUrl: https://gw.example.com/api/v1
      api: openai-completions       # or anthropic-messages
      apiKey: ${env:GW_API_KEY}     # resolved against `env:` above
      models:
        - id: some-model
          name: Some Model
```

`harness` is validated when the profile is resolved, so a typo is a
`ProfileError` at `start`. The registry's and the template's `harnesses:` maps
and `--harness-for` override it per hat. `builtin_providers` lets the engine's
route check accept a pi hat whose model ref uses one of the listed providers
without a `models.json` entry; it is persisted in `llm-wiring.json` as
`builtinProviders` and replayed by `resume`.

Resolution rules:

- `${env:…}`, `${file:…}`, `${cmd:…}` are resolved **on the host by ralphctl at
  container start** — secrets travel as container env / tmpfs files, never through
  the run dir or image.
- **Top-level `headers:` shorthand (#177)**: a profile-wide map, applied to the
  `headers:` map of EVERY provider under this profile's own `pi.providers`. A
  provider's own `headers:` map (see `pi:` above) still works and WINS on a
  same-named header — the top-level map only fills in headers that provider
  did not already set; any other top-level header still reaches that
  provider. Values accept the same `${env:}`/`${file:}`/`${cmd:}` resolution
  syntax as `env:`/`pi:` above, resolved on the host. Use the top-level form
  to set one header (an org id, a routing tag) once for every provider a
  multi-provider profile declares (see "Worked cross-family example" below);
  use the per-provider form when providers need different values for the
  same header name.
- `model` becomes the started job's plain `model` default unless overridden by
  `--model`/a template/the registry. `fast_model` is a profile-only value now
  (task 006 retired job.yaml's own `fast_model` key) — `ralphctl llm show`
  still surfaces it, but `start` no longer copies it into a job's job.yaml.
- `price_strategy` (v0.6, optional) declares which built-in rate table may derive a
  cost for routes this endpoint bills without quoting a price — `aws` for an
  AIGW/Bedrock-style gateway (it bills Bedrock list price, so ralphd's built-in
  table knows the rate), `none` to leave such a cost `unavailable`. Omit the key
  to have no opinion. `ralphctl start` uses it only when nothing more specific
  decided (explicit `--price-strategy` > `--template` > `ralphctl config set
  price_strategy` > this field), and writes the result into the run's `job.yaml`.
  A derived cost is always marked derived (`~$0.45 derived`), never passed off as
  a provider quote; see `docs/cli.md` ("Built-in AWS Bedrock rate table") and
  `docs/api.md` (`priceStrategy`). An unknown value here is an error at `start`
  time, not a silent fallback.
- `billing` (v0.32.1, #298, optional) says **who pays** for this profile's
  tokens, so `ralphctl cost`, `ralphctl status` and the hub can group a run's
  cost by payer instead of by model prefix (an `anthropic/` ref can be a
  subscription or a gateway). `payer` is a free-text label shown as-is, on
  one line (a control character such as a newline is a `ProfileError`);
  `basis` is one of `metered`, `subscription`, `chargeback`, `free`
  (case-insensitive, like `price_strategy`). Both values are literal: never
  resolved, never masked. `metered`/`chargeback` report the priced cost (the
  provider's quote, then `pricing:`, then the built-in table);
  `subscription`/`free` report `$0` and keep the would-be price apart as the
  list-equivalent, for those rows only. Fallbacks: no block means payer = the
  profile name and basis = `metered`, and a `harness: claude-code` profile on
  a subscription route is always `subscription` (any other basis is a
  `ProfileError`); one whose default `model` its `anthropic_compatible` block
  maps bills that block's basis instead (see "Claude Code on an
  Anthropic-compatible endpoint" below). A `harness:
  codex` profile bills `metered` by default and refuses `subscription` (a
  `ProfileError`, and `ralphctl start --billing-basis subscription` exits `2`
  with `--billing-basis 'subscription' contradicts harness 'codex'`); a codex
  hat is always stamped `metered` unless the profile labels it `chargeback`
  or `free`, with the profile's payer. In a mixed run
  a `pi` hat under a `claude-code` profile is stamped with the profile name
  and `metered`, and a `claude-code` hat on a subscription route under any
  other profile (or `--llm host`) with the registry `config.yaml`'s
  `billing.subscription_payer` (default `claude-code subscription`) and
  `subscription`; a `claude-code` hat whose resolved model the profile's
  `anthropic_compatible` block maps is stamped with the profile's own payer
  and the block's basis instead, whatever the profile's harness. Several profiles may share one payer
  label; their rows merge. `--llm host` takes payer and basis from the
  registry `config.yaml`'s `billing:` block (default `host models.json`,
  `metered`), and `--llm none` is never grouped. `ralphctl start
  --billing-payer`/`--billing-basis` override the profile for one run (see
  `docs/cli.md`, "Who pays"). `start` inlines the result into `job.yaml`, so
  editing the profile later never rewrites a run's history, and a run started
  before 0.32.1 keeps its old cost layout.
- `--llm-env KEY=VAL` on `start` layers on top of the profile.
- **`--llm-header NAME:VALUE`** (`NAME=VALUE` also accepted, repeatable, #177)
  sets that HTTP header on EVERY provider of the resolved pi config -- both
  this profile's own `pi.providers` and the `--llm host` copied
  `models.json`. A same-named header the provider already carries under its
  own `headers:` map (see `pi:` above) is overridden; any other header stays.
  Values accept `${env:}`/`${file:}`/`${cmd:}` exactly like `env:`/`pi:`
  above, resolved on the host. A `--template`'s own `job.yaml` may set
  `llm_header:` (a list of the same spec strings) as a default; the full
  order, weakest to strongest, is: this profile's own top-level `headers:`
  shorthand (above) < this profile's own `pi.providers.<p>.
  headers:` < the template's `llm_header:` list < an explicit `--llm-header`
  flag on the command line (a later spec for the same name always wins over
  an earlier one at the SAME level too). There is no registry-wide level.
  The resolved pairs are persisted beside `--llm-env`'s own env/mounts in
  `<config-dir>/llm-wiring.json`'s `headers` field (task 045) so `resume`
  reproduces them without the flag, or `resume --llm-header` overrides them
  (same override rule, applied to whatever was persisted) -- see
  `docs/cli.md`'s `ralphctl resume` section. **Task 010 (#14, requirement
  D.1)**: the same `headers` field also records a header that came only
  from THIS profile (the top-level `headers:` shorthand or a provider's own
  `headers:` map), with no `--llm-header` flag on the command line at all
  -- `llm_profiles.profile_effective_headers` folds the profile's own
  resolved `pi:` fragment into the flag's own map before persisting, flag
  still winning a same name. Task 047 (#177) makes every
  resolved header NAME visible on four surfaces (`ralphctl llm show`,
  `ralphctl status`, `ralphctl docs <run> job.yaml`, and the hub's run
  header, under the model line) -- but a VALUE that came from `${env:}`/
  `${file:}`/`${cmd:}` renders as `***` on every one of them (the same
  masking `pi:`/`env:` values already got); a literal value (a plain
  ticket id, say) stays visible. The one reader all four non-`llm-show`
  surfaces share is `llm_profiles.read_llm_wiring_headers`, over
  `llm-wiring.json`'s `headers` alongside the new `headerRefNames` list
  that names which of them came from a reference. That list is written
  whenever `headers` is non-empty — an EMPTY list when every value is a
  literal — so its absence can only mean the file predates task 047, and
  for such a file the reader masks every value (the header NAMES still
  show, and a later `resume --llm-header` records real provenance again):
  a task-045-era run resolved `${env:}` headers into `headers` with
  nothing marking them, and "literal" is not a guess a display surface
  may make about a resolved secret.
- `ralphctl llm test <profile>` verifies a profile end-to-end through the runner
  (see "Verifying a profile" below).

## Built-in profiles

Two names are always available without a profile file:

### `host` (the default)

Forward the host's existing LLM setup into the container:

1. Copy the host's pi provider/model configuration (`~/.pi/agent/settings.json`,
   `models.json`, `auth.json`) into `/config/pi/`.
2. **Resolve `!command` apiKey references.** pi supports
   `apiKey: "!some-command args"` (shell out per request). Such helper commands
   exist on the host, not in the container, so `ralphctl start` executes them
   on the host and injects the literal resolved value into the copied
   `models.json` (mode 0600, in the job's config dir — never the run dir).
   Trade-off: the value is frozen at start time; for long jobs with
   short-lived tokens, rotate mid-run via the container API's
   `PUT /config/llm` (see "Mid-run rotation" below).
3. Forward ONLY standard, vendor-documented credential env vars when set:
   `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY`,
   `AWS_REGION`, `AWS_DEFAULT_REGION`, `AWS_PROFILE`, `AWS_ACCESS_KEY_ID`,
   `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN`.
4. Mount `~/.aws` read-only when it exists.

**Design rule: no environment-specific vars are ever baked into ralphd code.**
Anything beyond the standard list — endpoint overrides, gateway bearer tokens,
SDK tuning knobs — must be forwarded explicitly per job:

```bash
ralphctl start ... --forward-env AWS_BEARER_TOKEN_BEDROCK \
                   --forward-env AWS_ENDPOINT_URL_BEDROCK_RUNTIME
# or wholesale by prefix:
ralphctl start ... --forward-env 'AWS_*'
```

Forward related vars **together**: a bearer token whose endpoint-override
variable is left behind will be sent to the vendor's real endpoint and
rejected (observed failure mode: `AccessDeniedException: Invalid API Key
format`). Prefix globs (`AWS_*`) are the safe way to keep a family of vars
intact. For a recurring setup, promote the flags into a named profile.

### `none`

Inject nothing; the operator supplies everything via `--llm-env`/`--env`/mounts.
For fully custom setups and debugging.

## Proven presets (shipped as examples)

These two ship in `examples/llm-profiles/` and are part of the v0.1 acceptance
tests — they prove the two mechanisms (SDK credential chain, custom gateway) that
everything else is a variation of. **The engine has no code specific to either;**
they are plain profiles.

### AWS Bedrock via the standard AWS credential chain

```yaml
# examples/llm-profiles/bedrock.yaml
description: AWS Bedrock, auth via host AWS CLI credentials/SSO
model: amazon-bedrock/anthropic.claude-opus-5
env:
  AWS_REGION: ${env:AWS_REGION}
  AWS_PROFILE: ${env:AWS_PROFILE}    # optional; omit to use default chain
mounts:
  - ~/.aws:/home/agent/.aws:ro
```

pi's Bedrock provider uses the standard AWS SDK credential chain, so mounting
`~/.aws` (config + SSO/credential cache) plus region is sufficient. Works with
static keys, SSO sessions, and assumed roles; token refresh caveats (e.g. expired
SSO mid-run) are surfaced as iteration failures and fixable live via
`PUT /config/llm`.

### Generic OpenAI/Anthropic-compatible gateway (endpoint + API key)

```yaml
# examples/llm-profiles/gateway.yaml
description: any bearer-token gateway exposing an Anthropic- or OpenAI-style API
model: my-gateway/big-model
fast_model: my-gateway/small-model
billing:
  payer: My gateway
  basis: chargeback
env:
  GW_API_KEY: ${cmd:aws secretsmanager get-secret-value --secret-id my-gw-key --query SecretString --output text}
pi:
  providers:
    my-gateway:
      baseUrl: https://my-gateway.example.com/api/v1
      api: anthropic-messages          # or openai-completions
      apiKey: ${env:GW_API_KEY}
      models:
        - id: big-model
        - id: small-model
```

This is the shape for corporate AI gateways (endpoint URL + rotating API key):
point `baseUrl` at the gateway, pick the wire API it speaks, list the model IDs it
fronts. Key rotation mid-run: re-resolve the profile on the host (`ralphctl
llm show gateway` prints it redacted) and push the fresh key with
`PUT /config/llm`.

### OpenAI-compatible gateways without the `developer` role

pi 1.10.0 (the version the image pins as `PI_VERSION`) sends the system prompt of a
**reasoning** model over an `openai-completions` provider with the `developer` role instead
of `system`. It does so by default for the `openai` provider and for a base URL on
`api.openai.com`; many OpenAI-compatible gateways reject that role with a 400. Declare it
per model with pi's own `compat` block, and pi sends `system` instead:

```yaml
description: OpenAI-compatible gateway that has no developer role
model: acme-gw/reasoner
pi:
  providers:
    acme-gw:
      baseUrl: https://llm.example.invalid/v1
      api: openai-completions
      apiKey: ${env:ACME_GW_KEY}
      models:
        - id: reasoner
          name: Reasoner
          reasoning: true
          compat:
            supportsDeveloperRole: false   # send `system`, never `developer`
```

`compat` is passed through to pi unchanged (`pi.providers` is merged verbatim), and a
model's value overrides the provider's own. `ralphctl llm test <profile>` pings the model
through the same path a run uses, so it shows the rejection before a run does.

### Worked cross-family example: one gateway, two model families, one bearer token

`pi.providers` is a map, so nothing above is limited to one provider per profile.
This ships as `examples/llm-profiles/aigw-cross-family.yaml` and is the profile
#60 pillar 4's "multi-provider auth stays a one-profile-per-run model" claim rests
on: it was verified against a live AIGW-style gateway that fronts a Bedrock-shaped
Anthropic route (`api: bedrock-converse-stream`) and an OpenAI-shaped route
(`api: openai-responses`) behind the **same bearer token** (see
`docs/prds/v0.11-a-model-per-hat.md`, "The gateway question is already answered —
cross-family is routable today").

```yaml
# examples/llm-profiles/aigw-cross-family.yaml
description: one gateway fronting a Bedrock-shaped Anthropic route and an OpenAI-shaped route, one bearer token
model: amazon-bedrock/eu.anthropic.claude-opus-5
billing:
  payer: AIGW gateway
  basis: chargeback
env:
  AIGW_BEARER_TOKEN: ${env:AIGW_BEARER_TOKEN}
pi:
  providers:
    amazon-bedrock:
      baseUrl: https://aigw.example.com/api/bedrock
      api: bedrock-converse-stream
      apiKey: ${env:AIGW_BEARER_TOKEN}
      models:
        - id: eu.anthropic.claude-opus-5
        - id: eu.anthropic.claude-sonnet-5
    aigw-openai:
      baseUrl: https://aigw.example.com/api/openai/v1
      api: openai-responses
      apiKey: ${env:AIGW_BEARER_TOKEN}
      models:
        - id: openai.gpt-5.6-sol
        - id: openai.gpt-5.6-luna
        - id: openai.gpt-5.6-terra
```

Both `pi.providers` entries resolve their `apiKey` from the exact same `env:`
entry: reaching a second model family through this ONE profile needed no
profile-format change, no second `--llm` on `start`, and no extra auth
plumbing — it is a `pi.providers` map with a second key, same as any other
multi-model profile. **Multi-provider auth stays one profile per run.**

With that one profile started (`--llm aigw-cross-family`), the per-hat table
(`docs/cli.md`, "Per-hat model table") can now configure an Anthropic planner
and worker verified by a model from the *other* family entirely — #60 pillar
4's own acceptance configuration:

```yaml
# job.yaml (or --model-for HAT=REF / a --template / <registry>/config.yaml)
models:
  planning: amazon-bedrock/eu.anthropic.claude-opus-5
  worker:   amazon-bedrock/eu.anthropic.claude-sonnet-5
  verify:   aigw-openai/openai.gpt-5.6-terra     # cross-family inspector
```

Every ref on the right resolves through the single `aigw-cross-family` profile
above — no second profile, no second bearer token, no per-provider auth wiring.

The same profile also answers the per-*tier* question (`docs/cli.md`,
"Per-(hat, tier) override table", [SPEC.md](../SPEC.md) §4.7): a `worker`
task that escalates to `hard` provisions a *different* Anthropic rung than its
`trivial`/`normal` work, while `verify` climbs a whole ladder in the *other*
family — one gateway, one bearer token, still no second profile:

```yaml
# job.yaml (or --model-for-tier HAT:TIER=REF / a --template / <registry>/config.yaml)
model_tiers:
  worker:                                            # trivial/normal stay on models.worker above
    hard: amazon-bedrock/eu.anthropic.claude-opus-5  # escalated rung only -- bigger Anthropic model
  verify:                                            # a full OpenAI-family ladder, cheapest to priciest
    trivial: {model: aigw-openai/openai.gpt-5.6-sol,   effort: low}
    normal:  {model: aigw-openai/openai.gpt-5.6-luna,  effort: medium}
    hard:    {model: aigw-openai/openai.gpt-5.6-terra, effort: high}
```

`worker`'s `trivial`/`normal` rungs are left unset, so they fall through to
`models.worker` above unchanged (`amazon-bedrock/eu.anthropic.claude-sonnet-5`)
— only the escalated `hard` rung actually differs. `verify`'s three rungs all
come from the OpenAI-shaped route on the *same* gateway, keyed by the same
`AIGW_BEARER_TOKEN`, resolved by the same `tiers.resolve_bundle`
(`(hat, effective_tier, host_map) -> HatBundle`) that resolves every other
hat's ladder — a cross-family worker/verify split at the plain per-hat level
and a cross-family ladder at the per-tier level cost the same one profile.

## Claude subscription

A profile can run hats on the `claude-code` harness, which drives the Claude Code
CLI with a Claude subscription token instead of an API gateway:

```yaml
# ~/.ralphd/llm-profiles/claude-sub.yaml
description: Claude subscription via Claude Code
harness: claude-code
builtin_providers: [anthropic]       # lets a pi hat use anthropic/* too
model: anthropic/claude-sonnet-5
env:
  CLAUDE_CODE_OAUTH_TOKEN: ${file:~/.config/claude/oauth-token}
billing:
  payer: Claude subscription
  basis: subscription
```

This ships as `examples/llm-profiles/claude-sub.yaml`. Every hat then runs on `claude-code`. A `claude-code` hat's model ref must be
`anthropic/*` (or unset, so the CLI picks its default); any other provider is
refused at start with exit `5`.

A mixed run keeps some hats on pi, for example review on an AIGW gateway while
the subscription does the rest. Point `--harness-for` at the hat:

```
ralphctl start --prd prd.md --llm claude-sub \
  --harness-for review=pi --model-for review=aigw-openai/some-model
```

or set `harnesses:` in the template's `job.yaml` or the registry's `config.yaml`:

```yaml
harnesses:
  review: pi
```

A profile carries one `pi:` fragment. For a mixed run where the pi hats use a
gateway, keep the gateway profile (`harness: pi`), put
`CLAUDE_CODE_OAUTH_TOKEN` in its `env:`, and select the subscription hats with
`--harness-for HAT=claude-code`.

Such a mixed run reports two payers (#298): the gateway profile's own
`billing:` for its pi hats, and the registry `config.yaml`'s
`billing.subscription_payer` (default `claude-code subscription`) for the
`claude-code` hats, which bill `subscription` unless their model is opted into an
`anthropic_compatible` endpoint. With `--llm claude-sub`
and a `review=pi` hat as above, review is stamped `claude-sub` and
`metered`; to show the gateway's own label instead, start on the gateway
profile and move the subscription hats with `--harness-for HAT=claude-code`. A
`claude-code` iteration that timed out, was interrupted or was killed at the
iteration cap before the SDK reported its list price still costs `$0`, but
its tokens have no list price: the subscription row's list-equivalent then
reads `$X+ (partial, rest unavailable)` and the `spend:` headline says
`would be $X+ at list, rest unavailable`. That is expected, not a pricing
fault.

The gateway's routing stays in the container env for the pi hats only. A
`claude-code` hat's wrapper removes `ANTHROPIC_BASE_URL`,
`AWS_BEARER_TOKEN_BEDROCK`, every `ANTHROPIC_BEDROCK_*` and `ANTHROPIC_VERTEX_*`
variable and `CLAUDE_CODE_USE_BEDROCK`/`CLAUDE_CODE_USE_VERTEX` from the
environment its CLI sees, so it always talks to `api.anthropic.com` with
`CLAUDE_CODE_OAUTH_TOKEN`, and the same profile serves both harnesses.

### When the provider refuses (`provider_refused`)

A refusal that waiting does not fix is not retried. It is an HTTP 400, 401, 403
or 404 from either harness: a bad request, rejected credentials, a missing
permission or model, or a subscription token sent from pi ("Third-party apps
now draw from your extra usage, not your plan limits"). A Claude Code CLI below
the minimum version is refused the same way. The iteration is classified
`refused`, nothing is spent from the outage budget, and the run ends `failed`
with `ending: provider_refused` (it is not paused). The notifier gets the
provider's message, scrubbed, and the run's `reason` (shown by `ralphctl
status`, beside its `ending:` line) quotes it and names the fix: the profile
or credentials (`PUT /config/llm`), then `ralphctl resume <run-id>`.

To continue, fix the cause, then resume:

1. Fix the profile or credentials. Rotate a rejected token, correct the model
   ref, or move the hat to the harness its token belongs to. A subscription
   token belongs on `harness: claude-code` (or `--harness-for HAT=claude-code`),
   never on a pi hat. Apply the change with `ralphctl llm` / `PUT /config/llm`
   (see Mid-run rotation below).
2. `ralphctl resume <run-id>` re-runs the same work. If the provider refuses
   again, the run ends `failed` with the same `ending` again.

## Verifying a profile

`ralphctl llm test <profile>` resolves the profile as `start` does, then pings
every distinct (harness, model) pair the run would use. Each ping goes through
the runner an iteration uses (`PiRunner`, `ClaudeCodeRunner` or, for a `codex` pair,
`CodexRunner`), in a throwaway
container from the run image, as the agent uid. It is judged by what the
runner reports, not by the exit status, so an in-band provider error fails it:

```
$ ralphctl llm test claude-sub
FAIL claude-code anthropic/claude-sonnet-5  refused: 400 invalid_request: ...
```

Each line is `ok  <harness>  <model>` or `FAIL <harness> <model>  <fault class>:
<message>`, with the provider's message scrubbed. The command exits `1` if any
pair fails.

Without job context the pair is the profile's `model` on the profile's
`harness:`. To check a whole run's wiring, add `--hats`: every hat and every
configured tier is merged from the registry's `config.yaml`, the `--template`
and the `--model-for`, `--model-for-tier` and `--harness-for` flags, as `start`
merges them, and each distinct pair is pinged once:

```
ralphctl llm test claude-sub --hats --template mixed \
  --harness-for review=pi --model-for review=aigw-openai/some-model
```

Plain or with `--hats`, what it pings is first checked as `start` checks a
run, with or without `--no-ping`: a `claude-code` hat whose model is neither
`anthropic/*` nor a key of the profile's `anthropic_compatible` `models`, or a
`codex` hat whose model is not an OpenAI-family route, is refused with
`start`'s message and exit `1` before any container runs. A `claude-code` hat
on a mapped model passes only when the profile env sets both of the block's
`base_url_env` and `token_env` variables; with either unset it is refused the
same way (`claude_code_endpoint_not_configured`), never sent to the
subscription.

A gateway that resolves only on the host (a tailnet or VPN name) cannot be
reached from the default docker bridge, and the ping fails `infra` with
`getaddrinfo ENOTFOUND`. `--network NET` puts every ping container on that
network, as `start --network` does; without the flag it takes the
`--template`'s `job.yaml` `network:`, then the registry's `network:`, then
the default bridge:

```
ralphctl llm test aigw-claude --hats --template deck --network host
```

When the runner exits non-zero without an error of its own, the `FAIL` line
reads `infra: the runner exited N: <tail>`, the tail being the last 300
characters of the child's stderr, scrubbed of the profile's secrets. A model
a `claude-code` hat's provider answers with `404 model_not_found` is `refused`,
not `infra`; a pi hat's gateway `404 model_not_found` stays `infra`, as in a run.

`--no-ping` stops after resolution. See `docs/cli.md` for every option.

## Mid-run rotation

`PUT /config/llm` replaces the container's LLM env
and pi fragments atomically; the next iteration's `pi` process picks them up. Use
cases: expired gateway keys, expired SSO, switching a stuck job to a different
model/provider without losing loop state.

## Security notes

- Profiles may *reference* secrets (`${env:}`/`${file:}`/`${cmd:}`); prefer that
  over literals so profile files are safe to share/commit.
- Resolved secret values exist only in container env / `/config` (tmpfs-backed for
  API-pushed creds) — never in `~/.ralphd/runs/` and never in API responses
  (`GET /config` redacts).
- `ralphctl llm show` prints the resolved profile with values masked.

## Codex reasoning effort

A hat on the `codex` harness sends its bundle's level (`thinking`, else
`effort`) to `codex` as `model_reasoning_effort`. The gateway accepts only
`low`, `medium` and `high`, so `CODEX_EFFORT_TABLE` (in `ralphd.harness.codex`)
maps the level:

| Hat level | `model_reasoning_effort` |
|-----------|--------------------------|
| `off`, `minimal`, `low` | `low` |
| `medium` | `medium` |
| `high`, `xhigh` | `high` |

An unset or unmapped level falls back to `medium`. The tier step-down of a
codex hat's verify tier works unchanged on this table: whatever level the
stepped-down rung carries maps to one of the three values.

## Claude Code on an Anthropic-compatible endpoint (`anthropic_compatible`)

By default every `claude-code` hat runs on the Claude subscription, with
`CLAUDE_CODE_OAUTH_TOKEN`. A profile can opt chosen models into an
Anthropic-compatible endpoint instead:

```yaml
anthropic_compatible:
  base_url_env: EXAMPLE_ANTHROPIC_ENDPOINT   # names of variables, never values
  token_env: EXAMPLE_ANTHROPIC_CRED
  billing: metered                           # metered | chargeback
  models:                                    # ralphd ref -> the endpoint's model name
    example/glm-x: glm-x-endpoint-name
```

Routing is by model. A `claude-code` hat whose resolved model ref (after tier
resolution) is a key of `models` is an opted-in hat: its Claude Code child gets
`ANTHROPIC_BASE_URL` and `ANTHROPIC_AUTH_TOKEN` from the two declared variables,
runs the endpoint's model name, and never receives `CLAUDE_CODE_OAUTH_TOKEN`.
Every other `claude-code` hat, an unmapped `anthropic/*` ref included, keeps the
subscription exactly as before, so one job can mix both, and a tier override
moves a hat on or off the endpoint with its model. The route check accepts a
mapped ref whatever its provider is spelled like and still refuses every other
non-`anthropic/*` ref on `claude-code`.

An opted-in hat fails closed. A missing or empty endpoint or token variable
refuses `start` (and `llm test`) naming the variable, and a dispatch that still
finds one unset ends with `claude_code_endpoint_not_configured`, a `refused`
fault (the `cc-endpoint` family); it never falls back to the subscription. The
two names must be valid variable names, differ, not be names ralphd reserves and
not collide with a provider block's `base_url_env`/`token_env`; `billing` and a
non-empty `models` are required. The token's value is redacted whatever its
variable is called and is kept out of every other hat's child environment,
except a hat whose own route reads that same variable (a `codex` hat on the
default gateway, when `token_env` is `AWS_BEARER_TOKEN_BEDROCK`). A declared
name that another harness also reads or strips still feeds the opted-in hat. The
block is persisted in the run's `llm-wiring.json` (`anthropicCompatible`), so
`resume` keeps it; a profile without the block changes nothing.

**Billing is decided per hat and model, not per harness.** An opted-in hat bills
the block's `billing` basis (`metered` or `chargeback`) under the profile's own
payer; every other `claude-code` hat stays `subscription` under the same payer
(or `subscription_payer` when the profile is not a `claude-code` one). So a job
can mix bases, a hat whose tiers cross a mapped and an unmapped model is stamped
per dispatch by the model that tier resolved to, and the router's and the
contract re-ask's side calls are stamped by their own model. A hat with any tier
rung on the subscription still counts as potentially notional in a spend cap's
display. The profile's own `billing.basis` follows its default `model`: when that
model is a key of `models` the profile bills the block's basis (the default, and
the only basis it accepts); otherwise `subscription` as before, and `ralphctl
start` applies the same rule to `--model` and `--billing-basis`.

The SDK's `total_cost_usd` is a list price, not what the endpoint charges, so
for an opted-in hat it is counted in none of `costUSD`, `costDerivedUSD` and
`listEquivalentUSD`. The cost is derived once per message from the operator's
`pricing:` rate for the **ralphd ref** (never the endpoint's model name, which
has no rate of its own) and is recorded as unknown, never as free, when the map
has none; a route declared `free:` is a priced `$0`. Provider spend caps and the
per-provider counters use the ralphd ref's provider, and the provider the wrapper
stamps on the call's messages is that provider too, not a fixed `anthropic`.
A spend cap holds an opted-in call to that derived cost message by message and
can stop it mid-stream; a subscription call is watched exactly as without the
block, on its folded `$0` until the SDK's list price arrives in the final result.
An opted-in call reports no subscription rate-limit window: it neither feeds nor
is held by the subscription's pre-start preempt report.

## Remapping a model's effort levels (`effort_map`)

A provider may accept other effort strings than the harness tables send, or may
accept a level (`max`) that a table has no row for. A profile's top-level
`models:` mapping lets one model entry say what its provider accepts. The key is
the model ref a hat runs on, and `effort_map` maps ralphd's thinking levels
(`off`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`) to the provider's
strings:

```yaml
models:
  example/model-a:
    effort_map:
      max: high          # the provider has no `max`
      xhigh: high
```

After a hat's model and level are resolved (tier, then hat, then the job default,
including a tier's own model and the one-step-lower level `tiers.lower_bundle`
gives a retry), the map of the model the dispatch actually runs on wins over the
harness's own table for that level:

| Harness | What the mapped string becomes |
|---------|--------------------------------|
| `pi` | the `--thinking` argument |
| `claude-code` | the SDK's `effort` option |
| `codex` | `model_reasoning_effort`, sent as written |

A level the map does not name behaves as without a map (`CODEX_EFFORT_TABLE`,
`EFFORT_TABLE`, pi's own level), and a model with no entry is unchanged. A tier
override to another model uses that model's map, not the hat's default model's.
A map is validated when the profile resolves: a key that is not a thinking level,
a value that is not a non-empty string, or an `effort_map` that is not a non-empty
mapping is a `ProfileError` at `start`. `ralphctl` persists the maps in the run's
`llm-wiring.json` (`models`), so `resume` keeps them. An entry without
`effort_map` declares nothing here.

## Codex through an OpenAI gateway

A hat on the `codex` harness runs the Codex CLI against an OpenAI-shaped AI
gateway. It needs an OpenAI-gateway profile, such as
`examples/llm-profiles/codex-aigw.yaml`:

```yaml
# examples/llm-profiles/codex-aigw.yaml
harness: codex
model: aigw-openai/openai.gpt-5.6-sol
billing:
  payer: AIGW gateway
  basis: chargeback
env:
  AIGW_OPENAI_BASE_URL: ${env:AIGW_OPENAI_BASE_URL}
  AWS_BEARER_TOKEN_BEDROCK: ${env:AWS_BEARER_TOKEN_BEDROCK}
pi:
  providers:
    aigw-openai:
      baseUrl: https://aigw.example.com/api/openai/v1
      api: openai-responses
      apiKey: ${env:AWS_BEARER_TOKEN_BEDROCK}
      models:
        - id: openai.gpt-5.6-sol
```

The wrapper needs exactly two variables: `AIGW_OPENAI_BASE_URL` (the base URL
written into `config.toml`) and `AWS_BEARER_TOKEN_BEDROCK` (the bearer token,
passed to `codex` only as the environment variable its config names). When
either is missing the wrapper does not start `codex`. The iteration ends with
a `message_end` of `stopReason` `error` whose `errorMessage` begins
`codex_gateway_not_configured` and names the missing variable, and the fault
classifier reports it as a configuration fault (the `codex-gateway` refusal
family): use an OpenAI-gateway LLM profile for the hat. A model on any other
route is refused earlier, at the route check.

**A declared wire and declared variable names.** A provider block under
`pi.providers.<name>` may declare, beside what pi reads (the same three keys are
also accepted in a block under the profile's own top-level `providers.<name>`,
shown after the bullets):

```yaml
env:
  EXAMPLE_ENDPOINT: ${env:EXAMPLE_ENDPOINT}
  EXAMPLE_CRED: ${env:EXAMPLE_CRED}
pi:
  providers:
    example:
      baseUrl: https://example.invalid/v1
      api: openai-responses
      apiKey: ${env:EXAMPLE_CRED}
      wire: openai-responses     # this provider speaks the OpenAI Responses wire
      base_url_env: EXAMPLE_ENDPOINT
      token_env: EXAMPLE_CRED
      models:
        - id: qwen-x
```

- `wire: openai-responses` makes a codex hat on `example/qwen-x` routable although
  the ref has no `openai` in it, and gives the hat an OpenAI-shaped thinking bundle
  (`effort`). The route check and `JobConfig.bundle_for` use the declared wire
  when there is one and the `openai` substring of the ref only as the fallback, so a
  ref on an undeclared provider is refused (or shaped) exactly as before.
- `base_url_env` and `token_env` name the variables that hold the endpoint and the
  bearer token. The codex wrapper uses them in place of `AIGW_OPENAI_BASE_URL` and
  `AWS_BEARER_TOKEN_BEDROCK` (the token's name becomes the config's `env_key`), keeps
  them through its environment scrub, and when either is missing it does not start
  `codex` (`codex_gateway_not_configured`, naming the declared variable).
- Each name must be a valid environment variable name (letters, digits and `_`, not
  starting with a digit, the whole string: a trailing newline or space is refused),
  the two must differ, and neither may be a name ralphd
  reserves (`RALPHD_*`, `PATH`, `HOME`, `CLAUDE_CODE_OAUTH_TOKEN` and the like). A
  declaration that breaks a rule is a `ProfileError` naming the provider.
- The same three keys may instead sit under a top-level `providers:` map of the
  profile, which leaves `pi.providers` for what pi reads:

  ```yaml
  providers:
    example:
      wire: openai-responses
      base_url_env: EXAMPLE_ENDPOINT
      token_env: EXAMPLE_CRED
  ```

  Both spellings are supported YAML inputs and resolve through the same
  validation and routing. A provider named in both has the union of its keys, and a
  key set to two different values is a `ProfileError`. A top-level block that
  declares any of the three carries nothing else (`baseUrl`, `models` and the rest
  stay under `pi.providers`). Anything else under `providers:` (a block that
  declares none of the three, or a `providers:` value that is not a mapping) is
  ignored unread, as in 0.42: a `${env:}`, `${file:}` or `${cmd:}` reference in it
  is never resolved, so it cannot fail the profile, and a `${cmd:}` there never
  runs. `provider_decls`
  is not a YAML key: it is what the resolved profile calls the validated result
  internally, `{provider: {wire, baseUrlEnv, tokenEnv}}`, and it is what lands in
  `llm-wiring.json` as `providers`.
- The three keys are ralphd's: they are removed from the `models.json` pi reads. They
  are persisted in the run's `llm-wiring.json` (`providers`: `wire`, `baseUrlEnv`,
  `tokenEnv`, names only), so `resume`, `resume --llm-header` and a plain resume
  after it, the engine's route check and `llm test` all route from the one record.
  A profile with none of them writes no `providers` key.
- The declared token's value is masked wherever the engine redacts, whatever its
  variable is called (the redactor's name pattern need not match), and no hat's
  child environment holds a token a provider declares for another provider: a codex
  or pi hat keeps only its own provider's, a claude-code hat none. This holds from
  the process the engine spawns, not only from the CLI it runs: the codex wrapper
  starts without `CLAUDE_CODE_OAUTH_TOKEN` or the rest of what it strips, and, on a
  provider that declares its own names, without `AIGW_OPENAI_BASE_URL` and
  `AWS_BEARER_TOKEN_BEDROCK`; the claude-code wrapper starts without
  `AWS_BEARER_TOKEN_BEDROCK`.
- A codex hat whose provider declares `base_url_env` or `token_env` is refused at
  start (and on every resume) when that variable is not set in the engine's
  environment, naming it, so the run never dispatches a hat its wrapper would refuse.
- `ralphctl llm test` resolves the same declarations: plain or with `--hats`, it
  refuses a ref the run's route check would refuse and a declared variable the
  profile env does not set, and the ping container gets the declarations staged
  beside the pi config, so the ping uses the route and variables a run uses.

Profile headers (a profile's `headers:`, a provider's own, and `--llm-header`
ones) reach `codex` the same way the token does. A header value can be a
credential resolved on the host from a reference that is the whole value, for
example `Authorization: ${env:AWS_BEARER_TOKEN_BEDROCK}`, an API key from
`${file:~/.creds/api-key}`, or `${cmd:printf 'Bearer %s' "$TOKEN"}` for a
prefixed token (a reference inside a longer string is not resolved). No header
value is ever written to `config.toml` or `wrapper.json`, and none appears in
the `codex` argv: the config's `env_http_headers` names an environment variable
per header and the runner puts the value in the wrapper's environment. The
wrapper and the runner mask each header value of at least 8 characters as
`[REDACTED:codex-header:<name>]` in `output.jsonl`, `output.codex.jsonl` and
`stderr.log`; a shorter value is not masked, but it is still never written to
`config.toml` or `wrapper.json`.

**What `codex` does not inherit.** The wrapper scrubs the environment `codex`
runs with:

| Dropped | Why |
|---|---|
| `OPENAI_API_KEY`, `CODEX_API_KEY`, `OPENAI_BASE_URL` | `codex` would prefer them to the gateway |
| every other `CODEX_*` and `OPENAI_*` variable | the engine sets none for a call |
| `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`, `ANTHROPIC_BEDROCK_*`, `ANTHROPIC_VERTEX_*`, `CLAUDE_CODE_*`, `CLAUDE_CONFIG_DIR`, `CLAUDECODE`, `CLAUDE_EFFORT`, `CLAUDE_PID` | the claude-code gateway routing |
| the engine control-plane coordinates | stripped for every harness |

It keeps `AWS_BEARER_TOKEN_BEDROCK` and `AIGW_OPENAI_BASE_URL`, and sets
`CODEX_HOME` to a per-call scratch directory.

**What is masked.** The token's value is replaced by
`[REDACTED:env:AWS_BEARER_TOKEN_BEDROCK]` in `output.jsonl`, in
`output.codex.jsonl` and in the wrapper's `stderr.log`. The engine's `scrub_text`
masks every line of `stderr.log` with the live redaction map before the line is
written (codex's stderr and the wrapper's own, a traceback included), so any
secret the engine knows (not only the token) is masked there too. A value is
masked however JSON escaping spells it, so a credential that contains a quote, a
backslash, a control or a non-ASCII character is gone from the decoded
`output.jsonl`, `output.codex.jsonl` and `stderr.log` lines, from the rendered
log and from `final_text`, not only from the raw text. That holds when the agent
nests the value in a JSON document inside a string, at any depth, when it
writes it with escapes such as `\u0022`, and when it echoes it as a bare escaped
string body with no quotes round it. `final_text` is masked with the live
redaction map too, so any secret the engine knows is masked there, not only the
token and the header values.

**Known limit.** The token is visible to the agent's shell. `codex` receives it
in its environment and runs the agent's commands as its children, so an agent
that runs `env` or `printenv` reads it. The masks keep the value out of the
files ralphd writes; they do not hide it from the agent. Use a gateway token
that is scoped to the run and revocable.
