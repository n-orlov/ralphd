"""Task 043 (#22): the semantic doc pass, with a check per correction.

The conformance family (`tests/component/docs/conformance/`, task 042) is the *mechanical* layer: it catches a
documented flag, subcommand, route or field **name** that does not exist. This
module is the layer that catches a documented name whose *meaning* is wrong --
the class of rot the semantic pass found by hand:

* `GET /version` was documented as returning a `"pi"` key it has never
  returned, and as being version-checked by `ralphctl` on connect (nothing in
  the CLI has ever called the route);
* the error body was documented as RFC 7807 `problem+json` with a `type`
  member; the engine sends FastAPI's `{"detail": {...}}` envelope around
  `{title, status, detail}` as plain `application/json`;
* `POST /pause` was documented as reporting `phase: paused` in `/status`; an
  operator pause changes no field at all -- it emits a `log` event and holds the
  loop (v0.18 task 036 adds ONE recorded pause, the engine's own
  `rejected_last_approach` escalation hold, and the check below pins that the
  operator pause is still not it);
* `GET /status`'s documented shape omitted six fields the engine always
  writes (`schemaVersion`, `createdAt`/`updatedAt`/`endedAt`, `reason`,
  `unconsumedSteering`, `graceReview`) and `GET /config`'s omitted two flags;
* every install line named the *console script* (`pipx install ralphctl`) as
  the distribution to install, which is `ralphd`.

Task 043b (#22) is slice 2, the same pass over `docs/cli.md` and
`docs/architecture.md`, and its checks live in the second half of this module:

* `--model-strategy` was documented with a fourth `custom` preset the parser
  rejects and `JobConfig.STRATEGY_TIERS` has never defined, and the presets
  were described in prose that had `balanced` routing only two phases strong;
* `ralphctl runs --state` was documented as a four-value choice set, omitting
  `starting` (it is an exact match on the recorded state, and every state a
  run dir can hold is filterable);
* the hub's log tail was documented as "reimplemented in `app.js`, not shared
  code" three screens after the endpoint it belongs to documents the opposite
  (task 014 moved the rendering server-side into `cli/log_render.py`);
* `resume` was documented as *not* replaying `--forward-env`/`--llm-env`/
  `--env` and as taking those flags again itself — it does replay them (from
  `env-wiring.json`) and has no such flags;
* the run dir was documented as mounted at `/run` holding a redacted
  `job.json`; it is `/run/ralphd`, there is no `job.json` anywhere (the job
  config is `<config-dir>/job.yaml`, verbatim at rest and redacted when read
  out), and the tree omitted five files the code writes;
* the phase-prompt list named a nonexistent `AGENT.md`, omitted `reflect.md`,
  and claimed all prompts are API-overridable (`PROMPT_NAMES` has four);
* the hub was documented as serving two endpoints with its static bundle
  "still pending", and the job image as a published `ghcr.io` reference.

Slice 2's own prose then needed two corrections of its own (found by the
independent verification of task 043b), and they have checks here too:

* `ralphctl watch` was documented as switching to raw event objects on
  "any non-TTY use" (also in `docs/tutorial.md`); `_follow_events` branches on
  `args.json` and nothing else, and the real command with stdout on a pipe
  prints the rendered `[<ts>] <type> {…}` lines;
* the hub's live-answer reads were called "the two (log tail, PRD,
  steering)" -- three names for two -- and run detail was put on the
  "on-disk by design" side although `run_detail()` proxies `GET /status` and
  `GET /tasks` and publishes a `live` flag (which is how `docs/cli.md`
  documents it, so the two docs contradicted each other).

Round 3 (the second independent verification of 043b) found three more, in the
first two sections of `docs/architecture.md`:

* the workspace was offered as "host bind-mount or named volume" (and in
  README's diagram as "mounted or volume"); `_parse_workspace_specs` resolves
  a host directory and exits 2 for anything else, so a volume name never
  reaches docker, and §3 of the same doc always listed the two real modes;
* the shared iteration budget was called `max_iterations`; the field, the
  `job.yaml` key and the published budget are all `iterations` (that check is
  the identifier scan in `conformance/test_name_claims.py`, the name layer);
* the engine was called `ralphd`, which is the *distribution*; the installed
  console script is `ralphd-engine`.

Each check is written against the code, not against the corrected prose, so it
keeps failing if the behaviour moves again.
"""

from __future__ import annotations

import ast
import asyncio
import json
import re
from pathlib import Path

import httpx
import pytest

from ralphd import API_VERSION, __version__
from ralphd.engine.api import create_app, problem
from ralphd.engine.config import MODEL_HATS, JobConfig
from ralphd.engine.loop import LoopSupervisor
from ralphd.engine.state import RunDir

REPO_ROOT = Path(__file__).resolve().parents[3]
API_DOC = REPO_ROOT / "docs" / "api.md"
CLI_DOC = REPO_ROOT / "docs" / "cli.md"
ARCH_DOC = REPO_ROOT / "docs" / "architecture.md"
ENGINE_DIR = REPO_ROOT / "src" / "ralphd" / "engine"
DOC_FILES = [REPO_ROOT / "README.md", *sorted((REPO_ROOT / "docs").glob("*.md")),
             REPO_ROOT / "SPEC.md"]


@pytest.fixture
def client(tmp_path):
    """The real engine app over an empty run dir, as an ASGI client factory."""
    run = RunDir(root=tmp_path)
    run.update_status(state="running")
    sup = LoopSupervisor(JobConfig(run_id="docs", infra_retry_backoff_s=[0.0],
                                  infra_retry_backoff_max_s=0.0), run, tmp_path)
    app = create_app(sup.cfg, run, sup)

    def open_client() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://engine")

    return open_client


def _request(client, method: str, path: str, **kwargs):
    async def go():
        async with client() as c:
            return await c.request(method, path, **kwargs)
    return asyncio.run(go())


def _section(text: str, heading: str) -> str:
    """One `### `-level section of a doc, heading line included."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(heading))
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].startswith("#") and not lines[i].startswith("####"):
            end = i
            break
    return "\n".join(lines[start:end])


# ---- GET /version: the documented response *is* the response ---------------

VERSION_SHAPE_RE = re.compile(r"`GET /version`[^`]*`(\{[^`]*\})`")


def _documented_version_keys(text: str) -> set[str]:
    shape = VERSION_SHAPE_RE.search(re.sub(r"\s+", " ", text))
    assert shape, "docs/api.md no longer shows GET /version's response shape"
    return set(re.findall(r'"([A-Za-z][A-Za-z0-9_]*)"\s*:', shape.group(1)))


def test_documented_version_response_keys_are_exactly_the_served_ones(client):
    served = _request(client, "GET", "/version")
    assert served.status_code == 200, served.text
    body = served.json()
    documented = _documented_version_keys(API_DOC.read_text())
    assert documented == set(body), (
        "docs/api.md documents a GET /version response the engine does not "
        f"send: documented {sorted(documented)}, served {sorted(body)}")
    assert body == {"ralphd": __version__, "api": API_VERSION}


def test_the_version_shape_check_would_catch_an_invented_key():
    doc = ('`GET /version` \u2192 `{"ralphd": "0.6.0", "api": 1, '
           '"pi": "<pi version>"}`. Breaking changes bump `api`.')
    assert _documented_version_keys(doc) == {"ralphd", "api", "pi"}


def test_no_doc_claims_ralphctl_version_checks_the_api_on_connect():
    """Nothing in the CLI calls `GET /version` or compares API_VERSION -- so no
    doc may promise it does. Delete this check the day the CLI grows the
    handshake (and assert the handshake instead)."""
    cli = (REPO_ROOT / "src" / "ralphd" / "cli" / "main.py").read_text()
    handshake = "/version" in cli or "API_VERSION" in cli
    claims = []
    for path in DOC_FILES:
        for lineno, line in enumerate(path.read_text().splitlines(), start=1):
            low = line.lower()
            if "compatib" not in low and "version check" not in low:
                continue
            if "ralphctl" in low and "connect" in low:
                claims.append(f"{path.relative_to(REPO_ROOT)}:{lineno}")
    assert bool(claims) == handshake, (
        f"docs promise a ralphctl/engine version handshake at {claims}, but "
        f"src/ralphd/cli/main.py has none")


# ---- the error body -------------------------------------------------------

BRACE_SPAN_RE = re.compile(r"`(\{[^`]*\})`")


def _claimed_error_members(paragraph: str) -> set[str]:
    """Field names the prose presents *inside a shape* (`{...}`).

    A name mentioned in plain prose ("there is no `type` member") is not a
    claim about the shape; a name inside braces is.
    """
    members: set[str] = set()
    for span in BRACE_SPAN_RE.findall(paragraph):
        if ":" in span:  # an object literal: keys only, never values
            members |= set(re.findall(r'"([A-Za-z][A-Za-z0-9_]*)"\s*:', span))
        else:            # a set of member names
            members |= set(re.findall(r'"([A-Za-z][A-Za-z0-9_]*)"', span))
    return members


def _errors_paragraph(text: str) -> str:
    return next(par for par in text.split("\n\n") if "Errors are" in par)


def test_the_documented_error_shape_is_the_shape_the_engine_sends(client):
    resp = _request(client, "GET", "/iterations/41")
    assert resp.status_code == 404
    body = resp.json()
    assert set(body) == {"detail"}, body
    assert set(body["detail"]) == {"title", "status", "detail"}, body
    assert resp.headers["content-type"].startswith("application/json")

    doc = API_DOC.read_text()
    claimed = _claimed_error_members(_errors_paragraph(doc))
    assert claimed == set(body) | set(body["detail"]), (
        "docs/api.md presents error members the engine does not send (or "
        f"omits ones it does): documented {sorted(claimed)}")
    assert "application/problem+json" not in doc, (
        "the engine serves errors as application/json; problem+json is the "
        "shape it borrows, not the media type it sends")


def test_the_error_shape_check_would_catch_the_rfc_7807_claim():
    old = ('Errors are RFC 7807 problem+json: `{"type", "title", "status", '
           '"detail"}`.')
    assert _claimed_error_members(old) == {"type", "title", "status", "detail"}
    assert problem(404, "no such iteration").detail.keys() == {
        "title", "status", "detail"}


# ---- a pause is not a phase (an OPERATOR pause is the only `paused` state) ---

PAUSED_PHASE_RE = re.compile(r"phase[^.\n]{0,12}`?[\"']?paused", re.IGNORECASE)
PAUSED_STATE_RE = re.compile(r"state[^.\n]{0,12}`?[\"']?paused", re.IGNORECASE)
# Prose that *denies* the paused phase names it without promising it -- the
# same per-mention escape hatch conformance/test_command_surface.py gives a deliberately
# wrong example. Deliberately narrow, and only on the mention's own line.
PAUSE_DENIALS = ("there is no", "not a state", "never")
# v0.36 requirement A: `state: "paused"` IS a recorded value, for exactly one
# writer -- the operator (`POST /pause`, recorded with `pausedBy: "operator"`).
# The engine never enters it; its older hold on the `rejected_last_approach`
# edge (v0.18, task 036) is gone, and a 0.35 run directory can still carry
# `pauseReason`. A line may claim the paused STATE only while naming the
# operator (or a 0.35 `pauseReason`); a doc that promises the engine (or an
# unattributed pause) records a paused state names none of them and is an
# offender, and no hatch at all exists for a paused PHASE.
ENGINE_PAUSE_MARKERS = ("pausereason", "rejected_last_approach", "pausedby",
                        "operator")


def _paused_phase_claims(text: str) -> list[str]:
    out = []
    for i, line in enumerate(text.splitlines(), start=1):
        low = line.lower()
        if any(d in low for d in PAUSE_DENIALS):
            continue
        if PAUSED_PHASE_RE.search(line):
            out.append(f"{i}: {line.strip()}")
        elif (PAUSED_STATE_RE.search(line)
              and not any(m in low for m in ENGINE_PAUSE_MARKERS)):
            out.append(f"{i}: {line.strip()}")
    return out


def test_neither_the_engine_nor_the_docs_knows_a_paused_phase():
    src = "\n".join(path.read_text() for path in
                    sorted((REPO_ROOT / "src").rglob("*.py")))
    assert 'phase="paused"' not in src and '"phase": "paused"' not in src
    offenders = {}
    for path in DOC_FILES:
        hits = _paused_phase_claims(path.read_text())
        if hits:
            offenders[str(path.relative_to(REPO_ROOT))] = hits
    assert not offenders, (
        "no pause of any kind is a phase, and `state: paused` is the operator's "
        "alone (pausedBy: operator); these docs promise a paused phase, or a "
        f"paused state with no operator named as its writer: {offenders}")


def test_the_paused_phase_check_would_catch_the_old_claim():
    assert _paused_phase_claims(
        "Pause holds before the next one (`state: running`, `phase: paused` "
        "reported in `/status`).")
    assert not _paused_phase_claims(
        'there is no `phase: "paused"`: the pause emits a log event')
    # the hatch is per-mention: a claim in its own sentence is still a claim
    assert _paused_phase_claims(
        "`/status` reports `phase: paused` while held at the boundary.")


def test_an_unattributed_claim_of_a_paused_state_is_still_an_offender():
    """A doc may say the OPERATOR's pause records `state: paused` (v0.36
    requirement A); one that promises a paused state with no writer named is
    caught."""
    assert _paused_phase_claims(
        "`POST /pause` sets `state: paused` in `/status`.")
    assert _paused_phase_claims(
        "A paused run reports `state: \"paused\"` while held at the boundary.")
    # ... while the operator-attributed claim the docs now really make passes
    assert not _paused_phase_claims(
        'the operator pause writes `state: "paused"` plus `pausedBy: '
        '"operator"` to status.json')


def test_pause_records_a_paused_state_and_pausedby_and_no_phase(client, tmp_path):
    before = json.loads((tmp_path / "status.json").read_text())
    resp = _request(client, "POST", "/pause", json={"note": "look first"})
    assert resp.status_code == 200 and resp.json() == {"paused": True}
    after = json.loads((tmp_path / "status.json").read_text())
    assert after.get("phase") == before.get("phase")
    assert after.get("state") == "paused" and before.get("state") == "running"
    assert after.get("pausedBy") == "operator"
    assert after.get("pauseNote") == "look first"
    # the engine's own reason field is never set by an operator pause
    assert after.get("pauseReason") is None
    events = (tmp_path / "events.jsonl").read_text()
    assert "paused at next iteration boundary" in events


# ---- GET /status and GET /config: documented shape vs written shape --------

def _status_fields_the_engine_writes() -> set[str]:
    """Every field name the engine passes to `update_status()` literally."""
    fields: set[str] = set()
    for path in sorted(ENGINE_DIR.glob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not isinstance(func, ast.Attribute) or func.attr != "update_status":
                continue
            fields |= {kw.arg for kw in node.keywords if kw.arg}
            for arg in node.args:
                if isinstance(arg, ast.Dict):
                    fields |= {k.value for k in arg.keys
                               if isinstance(k, ast.Constant)}
    return fields


def test_every_status_field_the_engine_writes_is_documented(client):
    fields = _status_fields_the_engine_writes()
    # the writers are real: `updatedAt` is stamped by update_status itself and
    # so is not a keyword anywhere -- assert it separately, from the file.
    assert len(fields) >= 20, sorted(fields)
    served = _request(client, "GET", "/status")
    assert served.status_code == 200, served.text
    assert "updatedAt" in served.json()
    doc = API_DOC.read_text()
    missing = sorted(f for f in fields | {"updatedAt"}
                     if f"`{f}`" not in doc and f'"{f}"' not in doc)
    assert not missing, (
        "docs/api.md's GET /status contract omits fields the engine writes "
        f"into status.json: {missing}")


def _documented_config_shape(text: str) -> dict:
    """`GET /config`'s example object, comments stripped, as real JSON."""
    block = re.search(r"```json\n(\{.*?)```", _section(text, "### `GET /config`"),
                      re.DOTALL)
    assert block, "docs/api.md no longer shows GET /config's response shape"
    body = re.sub(r"//[^\n]*", "", block.group(1))
    body = re.sub(r"\.\.\.\s*,?", "", body)
    body = re.sub(r",(\s*[}\]])", r"\1", body)
    return json.loads(body)


def test_the_documented_config_shape_has_the_effective_configs_own_keys():
    documented = _documented_config_shape(API_DOC.read_text())
    effective = JobConfig(run_id="docs").effective()
    added_by_the_route = {"prompts", "skills", "creds", "llmEnvKeys"}
    assert set(documented) == set(effective) | added_by_the_route
    for key in ("budgets", "flags", "model"):
        assert set(documented[key]) == set(effective[key]), key


def test_the_config_shape_check_would_catch_the_missing_flags():
    doc = API_DOC.read_text().replace(
        '"flags": {"vigilant": false, "onComplete": "idle", '
        '"onCompleteCmd": null, "reflect": false, "peerPlanReview": false, '
        '"peerVerdictGate": false, "operatorInputNeededPause": true, '
        '"inputTimeoutMin": 60, "confirmLastCurePass": false, '
        '"preReviewGateCmd": null, "midPlanReview": false, "routeTaskSelection": true, '
        '"prdBrief": true, "deadEnd": "resolve", "deadEndSource": "default", '
        '"deadEndResolutions": 6, "deadEndResolutionsPerTask": 2},',
        '"flags": {"vigilant": false, "onComplete": "idle"},')
    documented = _documented_config_shape(doc)
    assert set(documented["flags"]) != set(
        JobConfig(run_id="docs").effective()["flags"])


# ---- install lines name the distribution, not the console script -----------

INSTALL_RE = re.compile(r"\b(?:pipx|pip3?|uvx|uv tool) install "
                        r"([A-Za-z0-9._/-]+)")


def _packaging_names() -> tuple[str, set[str]]:
    """(distribution name, console script names) straight from pyproject."""
    text = (REPO_ROOT / "pyproject.toml").read_text()
    name = re.search(r'(?m)^name = "([^"]+)"', text).group(1)
    scripts = set(re.findall(r'(?m)^([A-Za-z0-9_-]+) = "ralphd\.', text))
    return name, scripts


def test_every_documented_install_command_names_the_distribution():
    distribution, scripts = _packaging_names()
    assert distribution == "ralphd" and "ralphctl" in scripts
    allowed = {distribution, ".", "./", "-e", "git+https://github.com/n-orlov/ralphd.git"}
    offenders = {}
    for path in DOC_FILES:
        bad = []
        for lineno, line in enumerate(path.read_text().splitlines(), start=1):
            for token in INSTALL_RE.findall(line):
                if token in allowed or token.startswith("-"):
                    continue
                if "/" in token:   # a path or a URL, not a distribution name
                    continue
                bad.append(f"{lineno}: install {token}")
        if bad:
            offenders[str(path.relative_to(REPO_ROOT))] = bad
    assert not offenders, (
        f"the installable distribution is {distribution!r} (it *provides* "
        f"{sorted(scripts)}); these lines install something else: {offenders}")


def test_the_install_check_would_catch_the_console_script_spelling():
    _distribution, scripts = _packaging_names()
    assert INSTALL_RE.findall("Install: `pipx install ralphctl` (or `uvx "
                              "ralphctl \u2026`).") == ["ralphctl"]
    assert "ralphctl" in scripts  # ...which is exactly what made it wrong
    assert INSTALL_RE.findall("`pipx install .` from a checkout") == ["."]


def test_the_install_check_is_substantive():
    found = [token for path in DOC_FILES
             for token in INSTALL_RE.findall(path.read_text())]
    assert len(found) >= 4, found


# ===========================================================================
# Task 043b (#22): the same pass over docs/cli.md and docs/architecture.md.
# ===========================================================================

# ---- a documented value list is the parser's own choice set ---------------

ALTERNATION_RE = re.compile(
    r"(?<![\w./-])([a-z][A-Za-z0-9-]*(?:\\?\|[a-z][A-Za-z0-9-]*)+)(?![\w./-])")


def _parser_choices() -> dict[str, set[str]]:
    """{flag: its argparse choices} over every subcommand."""
    from ralphd.cli.main import build_parser
    parser = build_parser()
    sub = parser._subparsers._group_actions[0]
    found: dict[str, set[str]] = {}
    for command in sub.choices.values():
        for action in command._actions:
            if action.choices and action.option_strings:
                for flag in action.option_strings:
                    found[flag] = set(action.choices)
    return found


def _choice_problems(text: str, choices: dict[str, set[str]]) -> list[str]:
    """Lines documenting a flag with an alternation that is not its choices.

    An alternation (`a|b|c`, or `a\\|b\\|c` inside a markdown table) on a line
    that documents the flag and names at least one real choice is a claim about
    the whole choice set, so it has to *be* the whole choice set.
    """
    problems = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for flag, valid in choices.items():
            if flag not in line:
                continue
            for span in ALTERNATION_RE.findall(line):
                claimed = set(re.split(r"\\?\|", span))
                if not claimed & valid or claimed == valid:
                    continue
                problems.append(
                    f"{lineno}: {flag} documented as {sorted(claimed)}, "
                    f"parser accepts {sorted(valid)}")
    return problems


def test_every_documented_value_list_is_the_parsers_own_choice_set():
    choices = _parser_choices()
    assert "--price-strategy" in choices and "--on-complete" in choices
    problems = _choice_problems(CLI_DOC.read_text(), choices)
    assert not problems, (
        "docs/cli.md documents flag values argparse would reject (or omits "
        f"ones it accepts): {problems}")


def test_the_choice_set_check_would_catch_an_invented_price_strategy():
    """Task 006 retired --model-strategy (the flag this check used to be
    pinned against) along with the STRATEGY_TIERS table it validated --
    --price-strategy is the other enumerated `start` flag with a doc-table
    row, so the mechanism is re-pinned against it instead of going untested.
    """
    choices = _parser_choices()
    old = ("| `--price-strategy S` | none | "
           "`none" + chr(92) + "|aws" + chr(92) + "|invented` " + chr(8212) +
           " derive a cost for unpriced routes |")
    assert _choice_problems(old, choices)
    assert "invented" not in choices["--price-strategy"]
    # the check is not vacuous: the corrected row passes
    assert not _choice_problems(old.replace(chr(92) + "|invented", ""), choices)


# ---- `runs --state` filters on every state a run dir can record -----------

def _documented_state_filter(text: str) -> set[str]:
    span = re.search(r"--state ([a-z_|]+)", text)
    assert span, "docs/cli.md no longer shows `ralphctl runs --state`'s values"
    return set(span.group(1).split("|"))


def test_the_documented_state_filter_names_every_state_a_run_can_record():
    from ralphd.engine.state import NONTERMINAL_STATES, TERMINAL_STATES
    every = set(NONTERMINAL_STATES) | set(TERMINAL_STATES)
    assert _documented_state_filter(CLI_DOC.read_text()) == every, (
        "`ralphctl runs --state` is an exact match on the recorded state, so "
        f"every one of {sorted(every)} is filterable")


def test_the_state_filter_check_would_catch_the_missing_starting_state():
    from ralphd.engine.state import NONTERMINAL_STATES
    old = "ralphctl runs [--state running|succeeded|failed|aborted]"
    assert "starting" in NONTERMINAL_STATES
    assert _documented_state_filter(old) != (
        set(NONTERMINAL_STATES) | {"succeeded", "failed", "aborted"})


# ---- the hub renders no log lines of its own ------------------------------

REIMPLEMENT_RE = re.compile(r"reimplement", re.IGNORECASE)
# Same per-mention hatch as the paused-phase check: prose that *denies* the
# client-side renderer names it without promising it.
REIMPLEMENT_DENIALS = ("no longer", "does not", "never", "used to", "pre-014",
                       "pre-task-014", "reimplements none", "rather than")


def _reimplementation_claims(text: str) -> list[str]:
    hits = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        low = line.lower()
        if not REIMPLEMENT_RE.search(low):
            continue
        if "app.js" not in low and "browser" not in low:
            continue
        if any(d in low for d in REIMPLEMENT_DENIALS):
            continue
        hits.append(f"{lineno}: {line.strip()}")
    return hits


def test_no_doc_claims_the_hub_client_reimplements_the_log_rendering():
    """Task 014 moved the rendering server-side; the code, not the prose, is
    the reason no doc may claim otherwise.

    Named "hub client", not "browser": the fast lane is selected with
    `-k 'not browser'`, which filters by NODE NAME, so a non-browser-tier test
    whose name contains "browser" is silently deselected from every fast-lane
    run (task 032). Only a test in the `-k browser` tier may carry the word.
    """
    hub = (REPO_ROOT / "src" / "ralphd" / "cli" / "ui_server.py").read_text()
    assert "log_render" in hub, "the hub no longer renders through log_render"
    app_js = (REPO_ROOT / "src" / "ralphd" / "cli" / "web" / "app.js").read_text()
    for event_rule in ("thinking_delta", "tool_call", "message_end"):
        assert event_rule not in app_js, (
            f"app.js branches on {event_rule} again: it renders pi events "
            "itself, and the docs' shared-renderer claim is now the wrong one")
    offenders = {}
    for path in DOC_FILES:
        hits = _reimplementation_claims(path.read_text())
        if hits:
            offenders[str(path.relative_to(REPO_ROOT))] = hits
    assert not offenders, (
        "the hub displays lines `cli/log_render.py` already rendered; these "
        f"docs still credit the browser with the rendering: {offenders}")


def test_the_reimplementation_check_would_catch_the_old_run_detail_claim():
    assert _reimplementation_claims(
        "markers \u2014 reimplemented in `app.js`, not shared code, since the CLI "
        "is Python and the bundle is browser JS), and a steering form")
    assert not _reimplementation_claims(
        "lines (one per DOM element, via `textContent`); it does not "
        "reimplement any event-to-text rendering rules of its own")


# ---- the run-dir tree is the run dir -------------------------------------

def _run_dir_tree_names(text: str) -> set[str]:
    """Entry names of architecture.md's `~/.ralphd/runs/<run-id>/` tree."""
    block = re.search(r"```\n~/\.ralphd/runs/<run-id>/(.*?)```", text, re.DOTALL)
    assert block, "docs/architecture.md no longer draws the run-dir tree"
    names = set()
    for line in block.group(1).splitlines():
        entry = re.match(r"^[\u2502\u251c\u2514\u2500\s]+([^\s#]+)", line)
        if not entry:
            continue
        name = entry.group(1).split("#")[0]
        if name and not name.endswith("/"):
            names.add(name)
    return names


def _run_dir_file_names(root: Path) -> set[str]:
    """Every file `RunDir` itself puts directly in a run dir."""
    from ralphd.engine.state import (
        HOST_FILE,
        OPERATOR_TERMINATION_FILE,
        TASKS_LAST_GOOD_NAME,
        RunDir,
    )
    run = RunDir(root=root)
    names = set()
    for attr in dir(type(run)):
        if attr.startswith("_") or not isinstance(
                getattr(type(run), attr, None), property):
            continue
        value = getattr(run, attr)
        if isinstance(value, Path) and value.parent == run.root and value.suffix:
            names.add(value.name)
    return names | {HOST_FILE, OPERATOR_TERMINATION_FILE, TASKS_LAST_GOOD_NAME,
                    "events.jsonl"}


def test_the_run_dir_tree_lists_every_file_the_run_dir_holds(tmp_path):
    documented = _run_dir_tree_names(ARCH_DOC.read_text())
    missing = sorted(_run_dir_file_names(tmp_path) - documented)
    assert not missing, (
        "docs/architecture.md's run-dir tree omits files the engine writes "
        f"into every run dir: {missing}")


def test_the_run_dir_tree_invents_no_file():
    """Every name in the tree must be a name the shipped code spells."""
    source = "\n".join(p.read_text() for p in
                       sorted((REPO_ROOT / "src").rglob("*.py")))
    invented = sorted(n for n in _run_dir_tree_names(ARCH_DOC.read_text())
                      if n not in source and not n.startswith("00"))
    assert not invented, (
        "docs/architecture.md's run-dir tree names files nothing writes: "
        f"{invented}")


def test_the_run_dir_tree_checks_would_catch_the_old_tree(tmp_path):
    old = ("```\n~/.ralphd/runs/<run-id>/          # mounted at /run\n"
           "\u251c\u2500\u2500 job.json            # immutable job config as launched\n"
           "\u251c\u2500\u2500 status.json         # engine-maintained\n"
           "\u251c\u2500\u2500 tasks.json          # task state (source of truth)\n```")
    names = _run_dir_tree_names(old)
    assert "job.json" in names and "host.json" not in names
    assert _run_dir_file_names(tmp_path) - names   # the omissions
    source = "\n".join(p.read_text() for p in
                       sorted((REPO_ROOT / "src").rglob("*.py")))
    assert "job.json" not in source                # ...and the invention


def test_the_job_config_is_a_yaml_file_in_the_config_dir():
    """`job.json` never existed: the job config is `<config-dir>/job.yaml`,
    written verbatim by `start` and redacted only when read out."""
    from ralphd.engine.state import JOB_CONFIG_FILE
    assert JOB_CONFIG_FILE == "job.yaml"
    cli = (REPO_ROOT / "src" / "ralphd" / "cli" / "main.py").read_text()
    assert '"job.yaml"' in cli or "'job.yaml'" in cli
    from ralphd.engine.redact import redact_job_yaml
    assert callable(redact_job_yaml)
    offenders = {}
    for path in [*DOC_FILES, *sorted((REPO_ROOT / "src").rglob("*.py"))]:
        hits = [f"{i}: {line.strip()}" for i, line
                in enumerate(path.read_text().splitlines(), start=1)
                if "job.json" in line]
        if hits:
            offenders[str(path.relative_to(REPO_ROOT))] = hits
    assert not offenders, (
        "nothing writes a `job.json`; the job config is "
        f"`<config-dir>/{JOB_CONFIG_FILE}`: {offenders}")


# ---- phase prompts: the shipped set, and which of them the API can replace -

PROMPTS_DIR = REPO_ROOT / "src" / "ralphd" / "prompts"


def _documented_prompt_files(text: str) -> set[str]:
    return set(re.findall(r"`([A-Za-z_-]+\.md)`",
                         _section(text, "### Phase prompts")))


def test_the_documented_phase_prompts_are_the_shipped_ones():
    shipped = {p.name for p in PROMPTS_DIR.glob("*.md")}
    assert shipped, PROMPTS_DIR
    assert _documented_prompt_files(ARCH_DOC.read_text()) == shipped, (
        f"docs/architecture.md's phase-prompt list is not {sorted(shipped)}")


def test_only_the_api_replaceable_prompts_are_documented_as_such():
    from ralphd.engine.config import PROMPT_NAMES
    section = _section(ARCH_DOC.read_text(), "### Phase prompts")
    shipped = {p.stem for p in PROMPTS_DIR.glob("*.md")}
    mount_only = shipped - set(PROMPT_NAMES)
    assert mount_only, (
        "every shipped prompt is now in PROMPT_NAMES -- say so plainly and "
        "delete this check")
    for name in mount_only:
        assert name in section, (
            f"`{name}` cannot be replaced through PUT /config/prompts/"
            f"{{name}} (PROMPT_NAMES = {list(PROMPT_NAMES)}); the section must "
            "say so instead of promising all prompts are overridable")


def test_the_prompt_checks_would_catch_the_old_claim():
    old = ("### Phase prompts\n\nPrompt templates live in the image at "
           "`/opt/ralphd/prompts/` -- one per phase (`planning.md`, "
           "`worker.md`, `review.md`, `task-verify.md`, plus the "
           "workspace-level agent instructions file `AGENT.md`). All are "
           "**overridable**.\n")
    documented = _documented_prompt_files(old)
    shipped = {p.name for p in PROMPTS_DIR.glob("*.md")}
    assert documented != shipped
    assert "AGENT.md" in documented and not list(REPO_ROOT.rglob("AGENT.md"))
    assert "reflect.md" in shipped and "reflect.md" not in documented


# ---- the model-resolution section names the retired knobs' replacement ----

def test_the_model_resolution_section_names_every_hat_and_no_retired_knob():
    """Task 006 retired `STRATEGY_TIERS`/`model_strategy`/`fast_model`
    entirely -- docs/architecture.md's section must no longer describe that
    table, and must instead name every hat `MODEL_HATS` lists."""
    section = _section(ARCH_DOC.read_text(), "### Model resolution")
    assert "STRATEGY_TIERS" not in section
    for hat in MODEL_HATS:
        assert hat in section, f"{hat!r} is not named in docs/architecture.md's Model resolution section"


def test_the_model_resolution_check_would_catch_the_old_strategy_table():
    old = ("### Model resolution\n\nPresets: `quality-first` (default; one "
           "strong model everywhere), `cost-optimized` (strong model for "
           "planning only), `balanced` (strong for planning + review).\n")
    section = _section(old, "### Model resolution")
    assert not all(hat in section for hat in MODEL_HATS)


# ---- the hub: the bundle ships, and the endpoint list is complete ---------

# The claim spans a line break in the wording it had, so this reads the
# paragraph, not the line (`_paused_phase_claims`' line scope would miss it).
PENDING_BUNDLE_RE = re.compile(
    r"bundle[^.]{0,160}?(still pending|is pending|not implemented|not yet "
    r"(?:shipped|implemented))", re.IGNORECASE)


def _pending_bundle_claims(text: str) -> list[str]:
    flat = re.sub(r"\s+", " ", text)
    return [m.group(0) for m in PENDING_BUNDLE_RE.finditer(flat)]


def test_the_static_hub_bundle_ships_and_no_doc_calls_it_pending():
    from ralphd.cli.ui_server import STATIC_DIR
    for name in ("index.html", "app.js", "style.css"):
        assert (STATIC_DIR / name).is_file(), name
    offenders = {}
    for path in DOC_FILES:
        hits = _pending_bundle_claims(path.read_text())
        if hits:
            offenders[str(path.relative_to(REPO_ROOT))] = hits
    assert not offenders, (
        f"the hub bundle ships in {STATIC_DIR.relative_to(REPO_ROOT)}; these "
        f"docs still call it pending: {offenders}")


def _hub_route_segments() -> set[str]:
    """The literals the hub's dispatcher compares path segments against."""
    source = (REPO_ROOT / "src" / "ralphd" / "cli" / "ui_server.py").read_text()
    segments: set[str] = set()
    for line in source.splitlines():
        if "segs" in line:
            segments |= set(re.findall(r'"([a-z][a-z-]*)"', line))
    return segments - {"api", "runs"}


def test_every_hub_endpoint_segment_is_documented_in_the_ui_section():
    section = _section(CLI_DOC.read_text(), "### `ralphctl ui")
    missing = sorted(s for s in _hub_route_segments() if s not in section)
    assert not missing, (
        "docs/cli.md's `ralphctl ui` section presents the whole JSON surface, "
        f"so it must document these routes too: {missing}")


def test_every_ralphctl_subcommand_has_its_own_section_in_cli_md():
    from ralphd.cli.main import build_parser
    verbs = set(build_parser()._subparsers._group_actions[0].choices)
    doc = CLI_DOC.read_text()
    documented = {verb for line in doc.splitlines() if line.startswith("#")
                  for verb in re.findall(r"`ralphctl ([a-z-]+)", line)}
    missing = sorted(verbs - documented)
    assert not missing, (
        f"docs/cli.md documents no section for: {missing}")


def test_the_hub_and_command_completeness_checks_are_substantive():
    assert len(_hub_route_segments()) >= 10, _hub_route_segments()
    section = _section(CLI_DOC.read_text(), "### `ralphctl ui")
    assert "nonexistent-route" not in section
    assert not _section(CLI_DOC.read_text(), "### `ralphctl ui").startswith("#\n")


# ---- the job image is built, not pulled -----------------------------------

def test_no_doc_names_a_published_registry_image_for_the_job_image():
    from ralphd.cli import image
    assert "/" not in image.IMAGE_REPO, image.IMAGE_REPO
    assert image.image_tag("deadbee") == f"{image.IMAGE_REPO}:deadbee"
    offenders = {}
    for path in DOC_FILES:
        hits = [f"{i}: {line.strip()}" for i, line
                in enumerate(path.read_text().splitlines(), start=1)
                if "ghcr.io" in line or "docker.io/" in line]
        if hits:
            offenders[str(path.relative_to(REPO_ROOT))] = hits
    assert not offenders, (
        f"v0.6 publishes no image; the job image is {image.IMAGE_REPO}:<hash> "
        f"built from the checkout: {offenders}")


def test_the_pending_bundle_check_would_catch_the_old_claim():
    assert _pending_bundle_claims(
        "gracefully instead of erroring (see [cli.md](cli.md)). The static "
        "bundle\nserved at non-`/api` paths is still pending (v0.3, task 034).")
    assert not _pending_bundle_claims(
        "The static bundle served at non-`/api` paths (`src/ralphd/cli/web/`) "
        "landed in v0.3 task 034.")


# ---- `ralphctl watch` is an event stream, not a TUI ------------------------

TUI_CLAIM_RE = re.compile(
    r"(?:^|[^\w-])(TUI|curses|gauges?|scrolling tail|press `?q`?)", re.IGNORECASE)
# The docs are allowed -- required, even -- to say the opposite.
TUI_DENIALS = ("not a tui", "no tui", "no curses", "ships no", "bubbletea",
               "instead of drawing", "rather than a tui", "no framework")


def _tui_claims(text: str) -> list[str]:
    """Lines that credit `watch` with a full-screen UI it does not have."""
    hits = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        low = line.lower()
        if "watch" not in low and "tui" not in low:
            continue
        if not TUI_CLAIM_RE.search(line):
            continue
        if any(d in low for d in TUI_DENIALS):
            continue
        hits.append(f"{lineno}: {line.strip()}")
    return hits


def test_ralphctl_watch_is_an_event_stream_and_no_doc_promises_a_tui():
    """`cmd_watch` prints one line per SSE event; there is no screen, no
    key handling and no gauge anywhere in the CLI (SPEC: no TUI framework)."""
    import inspect

    from ralphd.cli import main as cli_main
    assert "_follow_events" in inspect.getsource(cli_main.cmd_watch)
    follow = inspect.getsource(cli_main._follow_events)
    assert "data: " in follow and "print(" in follow, follow
    for absent in ("curses", "gauge", "tcsetattr", "cbreak"):
        assert absent not in follow.lower(), (
            f"_follow_events now does {absent!r}: `watch` grew a UI and the "
            "docs' event-stream description is the wrong one")
    # ...and the whole CLI imports no TUI/curses framework
    cli_source = "\n".join(p.read_text() for p in
                          sorted((REPO_ROOT / "src" / "ralphd" / "cli").rglob("*.py")))
    assert not re.search(r"^\s*import (curses|rich|textual|blessed)",
                         cli_source, re.MULTILINE), "the CLI imports a TUI library"
    offenders = {}
    for path in DOC_FILES:
        hits = _tui_claims(path.read_text())
        if hits:
            offenders[str(path.relative_to(REPO_ROOT))] = hits
    assert not offenders, (
        "`ralphctl watch` prints `[ts] type {...}` lines (NDJSON with "
        f"--json); these docs still describe a TUI: {offenders}")


def test_the_tui_check_would_catch_the_old_watch_description():
    assert _tui_claims(
        "Live TUI: task table, phase/approach/iteration header, budget + cost "
        "gauges,\nscrolling tail of agent output, pending steering. Read-only; "
        "`q` quits.") == [
        ("1: Live TUI: task table, phase/approach/iteration header, budget + "
         "cost gauges,")]
    assert _tui_claims("A live TUI, `q` to quit")
    assert _tui_claims("the `watch` cost gauge renders through format_cost")
    assert _tui_claims("`ralphctl watch` renders a TUI:\ntask table, current "
                       "phase/iteration, tail of agent output, budget gauge.")
    assert not _tui_claims(
        "Live **event stream**, not a TUI: `watch` subscribes to the run's\n"
        "`GET /events?since=0` and prints one line per event as it arrives.")


# ---- `watch`'s raw-event format is the --json flag, not the stream ---------
#
# Task 043b, second pass: the rewritten `watch` paragraph carried the old
# claim that "any non-TTY use" (a pipe) also switches the output to raw event
# objects. `_follow_events` branches on `args.json` and on nothing else -- the
# flag is a plain top-level `store_true` and no code assigns it -- so a script
# reading a pipe gets exactly the same `[<ts>] <type> {...}` lines a terminal
# does unless it asks for `--json`.

STREAM_SHAPE_WORDS_RE = re.compile(r"raw event|event object|NDJSON|JSON object",
                                   re.IGNORECASE)
STREAM_PIPE_WORDS_RE = re.compile(
    r"non-tty|not a tty|no tty|\bpipes?\b|\bpiped\b|\bpiping\b|non-interactive|"
    r"not a terminal|isn't a terminal", re.IGNORECASE)
# Saying that the format does NOT depend on the stream is the correction, not
# the defect.
STREAM_DENIALS_RE = re.compile(
    r"does not depend|never depends|only switch|nothing else changes|"
    r"does not turn it into|regardless of", re.IGNORECASE)


def _tty_conditional_stream_claims(text: str) -> list[str]:
    """Sentences that make the raw-event output of an event stream conditional
    on the stream being a pipe rather than on the `--json` flag."""
    hits = []
    for para in re.split(r"\n\s*\n", text):
        flat = re.sub(r"\s+", " ", para).strip()
        if "--json" not in flat:
            continue
        for sentence in re.split(r"(?<=[.;]) ", flat):
            if "--json" not in sentence:
                continue
            if not STREAM_SHAPE_WORDS_RE.search(sentence):
                continue
            if not STREAM_PIPE_WORDS_RE.search(sentence):
                continue
            if STREAM_DENIALS_RE.search(sentence):
                continue
            hits.append(sentence)
    return hits


def test_the_event_stream_format_switches_on_the_json_flag_only():
    """Code side of the claim: one branch, `args.json`, nowhere assigned."""
    import inspect

    from ralphd.cli import main as cli_main
    follow = inspect.getsource(cli_main._follow_events)
    assert "args.json" in follow, follow
    for absent in ("isatty", "stdout.isatty", "os.isatty"):
        assert absent not in follow, (
            f"_follow_events now consults {absent!r}: the docs' 'the format "
            "depends only on --json' claim would be the wrong one")
    action = next(a for a in cli_main.build_parser()._actions
                  if "--json" in a.option_strings)
    assert action.nargs == 0 and action.const is True and action.default is False, (
        "--json is no longer a plain flag; its default may now come from the "
        f"stream: {action!r}")
    cli_source = "\n".join(p.read_text() for p in
                         sorted((REPO_ROOT / "src" / "ralphd" / "cli").rglob("*.py")))
    assert not re.search(r"\bargs\.json\s*=[^=]", cli_source), (
        "something assigns args.json, so --json may no longer be the only "
        "switch the event stream honours")


def test_no_doc_makes_the_event_stream_format_depend_on_a_pipe():
    offenders = {}
    for path in DOC_FILES:
        hits = _tty_conditional_stream_claims(path.read_text())
        if hits:
            offenders[str(path.relative_to(REPO_ROOT))] = hits
    assert not offenders, (
        "`ralphctl watch` prints its rendered lines whether stdout is a "
        "terminal or a pipe; only the global --json flag switches to raw "
        f"event objects. These docs still claim otherwise: {offenders}")


def test_the_stream_format_check_would_catch_the_old_non_tty_claim():
    assert _tty_conditional_stream_claims(
        "run from event 0 first. With `--json` (or any non-TTY use) each line "
        "is the\nraw event object instead, i.e. NDJSON a script can parse.")
    assert _tty_conditional_stream_claims(
        "Non-TTY/`--json`: streams SSE events as NDJSON.")
    assert _tty_conditional_stream_claims(
        "With `--json` (or piped to a script) each line is the raw event "
        "object instead - NDJSON.")
    assert not _tty_conditional_stream_claims(
        "With the global `--json` flag each line is the raw event object "
        "instead, i.e. NDJSON a script can parse. That flag is the only "
        "switch: piping the default output still gives you the rendered "
        "lines.")


def test_a_piped_watch_prints_rendered_lines_and_json_only_on_demand(tmp_path):
    """Empirical side: the real `ralphctl watch` over a stub SSE API, with
    stdout on a pipe (never a TTY in a test), prints `[<ts>] <type> {...}`
    lines that are NOT parseable as JSON -- and the same run with the global
    `--json` flag prints one JSON object per line."""
    import os
    import subprocess

    from tests.conftest import RALPHCTL
    from tests.component.cli.test_cli_watch_resumed_run import StubEventApi, _seed

    events = [
        {"id": 1, "ts": "2026-01-01T00:00:00Z", "type": "iteration", "n": 1},
        {"id": 2, "ts": "2026-01-01T00:00:01Z", "type": "state",
         "state": "succeeded"},
    ]
    outputs = {}
    for label, argv in (("default", []), ("json", ["--json"])):
        registry = tmp_path / label
        api: StubEventApi
        _, api = _seed(registry, "piped-run", events, state="succeeded")
        try:
            proc = subprocess.run(
                [str(RALPHCTL), *argv, "watch", "piped-run"],
                env={**os.environ, "RALPHD_REGISTRY": str(registry)},
                capture_output=True, text=True, timeout=60)
        finally:
            api.close()
        assert proc.returncode == 0, proc.stderr
        outputs[label] = [ln for ln in proc.stdout.splitlines() if ln.strip()]

    assert outputs["default"] == [
        '[2026-01-01T00:00:00Z] iteration {"n": 1}',
        '[2026-01-01T00:00:01Z] state {"state": "succeeded"}',
    ], outputs["default"]
    for line in outputs["default"]:
        with pytest.raises(json.JSONDecodeError):
            json.loads(line)
    assert [json.loads(ln) for ln in outputs["json"]] == events, outputs["json"]


# ---- which hub reads answer live, and which are on-disk by design ---------

UI_SERVER = REPO_ROOT / "src" / "ralphd" / "cli" / "ui_server.py"

# The words architecture.md's hub paragraph uses for each hub view function
# that asks the run's container API first. The *set* of such functions is
# derived from the code (`_proxying_hub_views`); this map only translates a
# function name into the prose's label for it.
LIVE_VIEW_LABELS = {
    "run_detail": "run detail",
    "rendered_log_lines": "log tail",
    "prd_text": "PRD",
    "steering_list": "steering history",
}
NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6}


def _proxying_hub_views() -> set[str]:
    """Hub view functions that read the run's live container API before
    falling back to the on-disk snapshot -- i.e. those calling `_proxy_text`
    or `_proxy_json` with a `GET`. The `POST` proxies (`steer`, `retry`) are
    mutations, not reads, and are deliberately not in this set."""
    tree = ast.parse(UI_SERVER.read_text())
    views: set[str] = set()
    for top in tree.body:
        if not isinstance(top, ast.FunctionDef):
            continue
        for node in ast.walk(top):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            if node.func.id == "_proxy_text":
                views.add(top.name)
            elif node.func.id == "_proxy_json":
                method = node.args[2] if len(node.args) > 2 else None
                if isinstance(method, ast.Constant) and method.value == "GET":
                    views.add(top.name)
    return views


def _live_answer_problems(text: str, labels: dict[str, str]) -> list[str]:
    """Ways the prose's live-vs-on-disk split disagrees with `labels`."""
    flat = re.sub(r"\s+", " ", text)
    match = re.search(r"the ([a-z]+) live-answer reads \(([^)]*)\)", flat)
    if not match:
        return ["no doc states which of the hub's reads answer live"]
    problems = []
    if NUMBER_WORDS.get(match.group(1)) != len(labels):
        problems.append(f"counted {match.group(1)!r}, there are {len(labels)}")
    listed = {part.strip(" `") for part in match.group(2).split(",")}
    if listed != set(labels.values()):
        problems.append(f"lists {sorted(listed)}, the code says "
                        f"{sorted(labels.values())}")
    rest = flat.split("while the rest", 1)[-1].split("The static bundle", 1)[0]
    for label in labels.values():
        if label in rest:
            problems.append(f"calls {label!r} on-disk by design; it proxies")
    return problems


def test_the_hub_reads_the_docs_call_live_are_the_ones_that_proxy():
    proxying = _proxying_hub_views()
    assert proxying == set(LIVE_VIEW_LABELS), (
        "the set of hub views that proxy a live run changed; docs/architecture."
        f"md's live-answer sentence and LIVE_VIEW_LABELS must follow: {proxying}")
    # Every one of them publishes the `live` flag the docs promise, and none
    # of the on-disk-only routes does.
    assert UI_SERVER.read_text().count('"live"') == len(proxying)
    problems = _live_answer_problems(ARCH_DOC.read_text(), LIVE_VIEW_LABELS)
    assert not problems, f"docs/architecture.md: {problems}"


def test_cli_md_documents_the_same_live_reads_as_the_code():
    section = _section(CLI_DOC.read_text(), "### `ralphctl ui")
    flat = re.sub(r"\s+", " ", section)
    # The run-detail endpoint is one of the live-answer reads: its own entry
    # must say so, since architecture.md now classifies it that way too.
    detail = flat.split("`GET /api/runs/<id>`", 1)[-1].split(
        "`GET /api/runs/<id>/logs", 1)[0]
    assert "live" in detail and "on-disk" in detail, detail[:400]


def test_the_live_answer_check_would_catch_the_old_two_reads_claim():
    old = ("the rule they share is that the two live-answer reads (log tail, "
           "PRD, steering) proxy each run's container API when reachable and "
           "fall back to the on-disk snapshot otherwise, so a dead run "
           "degrades gracefully instead of erroring, while the rest are "
           "on-disk by design. The static bundle served at non-`/api` paths "
           "landed in v0.3.")
    problems = _live_answer_problems(old, LIVE_VIEW_LABELS)
    assert any("counted" in p for p in problems), problems
    assert any("lists" in p for p in problems), problems
    fixed = ("the four live-answer reads (run detail, log tail, PRD, steering "
             "history) proxy each run's container API when reachable, while "
             "the rest - the run list, one iteration - are on-disk by design. "
             "The static bundle landed in v0.3.")
    assert not _live_answer_problems(fixed, LIVE_VIEW_LABELS)


# ---- the workspace has two modes, and neither is a volume ----------------
# Round 3 of the semantic pass (found by the independent verification of
# 043b): the overview bullet offered "host bind-mount or named volume" and
# README's diagram "(mounted or volume)", while the only workspace flag
# resolves a host path and exits 2 for anything that is not a directory --
# a volume name can never reach docker. §3 of the same doc has always
# enumerated the two real modes.

CLI_MAIN = REPO_ROOT / "src" / "ralphd" / "cli" / "main.py"

VOLUME_MODE_RE = re.compile(
    r"(?:bind[- ])?mount(?:ed|s)?\s+or\s+(?:a\s+)?(?:named\s+)?volume"
    r"|(?:named\s+)?volume\s+or\s+(?:a\s+)?(?:bind[- ])?mount(?:ed)?",
    re.IGNORECASE)
VOLUME_DENIALS = ("there is no", "no named-volume", "never a volume",
                  "not a volume")


def _volume_workspace_claims(text: str) -> list[str]:
    """Sentences offering a volume as a way to supply the workspace."""
    flat = re.sub(r"\s+", " ", text)
    claims = []
    for m in VOLUME_MODE_RE.finditer(flat):
        window = flat[max(0, m.start() - 140):m.end() + 140]
        if "workspace" not in window.lower():
            continue  # the sibling-container cache volumes are real
        if any(d in window.lower() for d in VOLUME_DENIALS):
            continue
        claims.append(window.strip())
    return claims


def test_the_workspace_is_a_host_path_and_no_doc_offers_a_volume():
    from ralphd.cli.main import _parse_workspace_specs

    # Code side: the one workspace flag resolves a host directory, so a
    # volume name is a startup error, not a second mode.
    with pytest.raises(SystemExit) as exc:
        _parse_workspace_specs(["ralphd-workspace-volume-that-is-no-dir"])
    assert exc.value.code == 2
    assert _parse_workspace_specs([str(REPO_ROOT)]) == [(None, REPO_ROOT)]
    main_src = CLI_MAIN.read_text()
    assert "volume create" not in main_src and "--mount" not in main_src

    offenders = {}
    for path in DOC_FILES:
        claims = _volume_workspace_claims(path.read_text())
        if claims:
            offenders[str(path.relative_to(REPO_ROOT))] = claims
    assert not offenders, (
        f"docs offer a workspace mode the CLI cannot take: {offenders}")


def test_the_volume_mode_check_would_catch_the_old_overview_bullet():
    assert _volume_workspace_claims(
        "- a **workspace**: the code being worked on (host bind-mount or "
        "named volume)")
    assert _volume_workspace_claims(
        "|  ~/.ralphd/llm-profiles/    |  /workspace (mounted or volume)   |")
    assert _volume_workspace_claims(
        "the workspace arrives as a named volume or bind mount")
    # A cache volume for a sibling toolchain is a different thing entirely,
    # and the corrected bullet names the two real modes.
    assert not _volume_workspace_claims(
        "Mount a **named volume** for the toolchain's caches, or bind-mount "
        "a host dir, so a rebuild does not re-download its dependencies.")
    assert not _volume_workspace_claims(
        "- a **workspace**: the code being worked on, either an existing host "
        "checkout bind-mounted in or a directory the engine creates on the "
        "run dir (there is no named-volume mode)")


# ---- the engine is the console script pyproject installs ------------------

PYPROJECT = REPO_ROOT / "pyproject.toml"
ENGINE_ENTRY_POINT = "ralphd.engine.main"


def _console_scripts() -> dict[str, str]:
    import tomllib

    with PYPROJECT.open("rb") as fh:
        return tomllib.load(fh)["project"]["scripts"]


def test_the_overview_names_the_engines_real_console_script():
    scripts = _console_scripts()
    engine = [name for name, target in scripts.items()
              if target.startswith(ENGINE_ENTRY_POINT)]
    assert len(engine) == 1, scripts
    match = re.search(r"the \*\*engine\*\* \(`([A-Za-z0-9_.-]+)`",
                      ARCH_DOC.read_text())
    assert match, "docs/architecture.md's overview no longer names the engine"
    assert match.group(1) == engine[0], (
        f"the overview calls the engine {match.group(1)!r}; the installed "
        f"console script is {engine[0]!r} (the distribution is named "
        f"{'ralphd'!r}, which is not a command)")


# ---- the hub's render rule is stated, and derived from the guard ----------

APP_JS = REPO_ROOT / "src" / "ralphd" / "cli" / "web" / "app.js"

# Task 016 (#27)'s stale-response guard: every render closure re-checks its
# own captured generation against the live one before touching the DOM or
# installing a refresh timer. This is the mechanism the render-rule prose
# (docs/architecture.md §7, task 018) names as *why* the hub "never applies
# a response it did not ask for" -- so the check for the prose's claim is a
# check that this exact guard is still present in both renderers, not a
# check on the prose itself.
RENDER_GUARD_RE = re.compile(r"myGen\s*!==\s*renderGeneration")


def _render_rule_stated(text: str) -> bool:
    low = " ".join(text.lower().split())
    return ("renders decisions python made" in low
            and "never applies a response it did not ask for" in low)


def test_the_render_rule_is_stated_and_the_guard_exists_in_app_js():
    assert _render_rule_stated(ARCH_DOC.read_text()), (
        "docs/architecture.md no longer states the hub's render rule (task "
        "018, #27): that it renders decisions Python made and never applies "
        "a response it did not ask for")
    app_js = APP_JS.read_text()
    hits = RENDER_GUARD_RE.findall(app_js)
    # renderRunList and renderRunDetail each check it before painting the
    # DOM, and again before installing their refresh timer -- at least one
    # hit per renderer's two call sites is the derived evidence for the
    # doc's claim; losing the guard from either renderer breaks the rule
    # the prose asserts, so require it to appear more than once (a single
    # remaining occurrence would mean one renderer regressed to unguarded).
    assert len(hits) >= 2, (
        "app.js no longer carries the myGen !== renderGeneration guard in "
        "both renderers -- the render-rule claim in docs/architecture.md is "
        f"no longer backed by the code (found {len(hits)} occurrence(s))")


def test_the_render_rule_check_would_catch_a_removed_guard():
    """Mutation case: strip the guard from a copy of app.js's text and the
    same check that passes above must fail."""
    app_js = APP_JS.read_text()
    assert RENDER_GUARD_RE.search(app_js), "nothing to strip -- fix the fixture"
    mutated = RENDER_GUARD_RE.sub("true", app_js)
    hits = RENDER_GUARD_RE.findall(mutated)
    assert len(hits) == 0
    assert not (len(hits) >= 2)


def test_the_render_rule_prose_check_would_catch_a_missing_statement():
    assert not _render_rule_stated(
        "the hub is a plain JS client with no build step, talking only to "
        "the JSON endpoints ui_server.py serves")
    assert _render_rule_stated(
        "The hub renders decisions Python made and never applies a "
        "response it did not ask for.")


# ---- a self-dev wave runs the installed engine, not the workspace's ------
# (v0.20.1 requirement E.6)

def _states_installed_engine_runs_selfdev(text: str) -> bool:
    low = " ".join(text.lower().split())
    return (
        "self-dev wave" in low
        and "installed" in low
        and ("not the workspace" in low or "never the tree" in low
             or "not about this engine" in low)
    )


def _states_permissive_then_required(text: str) -> bool:
    low = " ".join(text.lower().split())
    return (
        "permissive" in low
        and "required" in low
        and "wave n" in low
        and ("n+1" in low or "n + 1" in low)
    )


def test_architecture_doc_states_selfdev_runs_the_installed_engine():
    text = ARCH_DOC.read_text()
    assert _states_installed_engine_runs_selfdev(text), (
        "docs/architecture.md no longer states that the engine executing a "
        "self-dev wave is the installed version rather than the "
        "workspace's (v0.20.1 requirement E.6)")


def test_architecture_doc_states_the_permissive_then_required_rule():
    text = ARCH_DOC.read_text()
    assert _states_permissive_then_required(text), (
        "docs/architecture.md no longer states that a newly required "
        "contract/findings field must land permissive in wave N and only "
        "become required in wave N+1 (v0.20.1 requirement E.6)")


def test_selfdev_and_permissive_checks_would_catch_a_missing_statement():
    unrelated = (
        "The hub renders decisions Python made and never applies a "
        "response it did not ask for."
    )
    assert not _states_installed_engine_runs_selfdev(unrelated)
    assert not _states_permissive_then_required(unrelated)
    assert _states_installed_engine_runs_selfdev(
        "A self-dev wave runs the installed engine, never the tree the "
        "current iteration is editing -- not the workspace's copy.")
    assert _states_permissive_then_required(
        "A newly required contract field lands permissive in wave N and "
        "becomes required in wave N+1.")


# ---- a derived-cost figure is a lower bound with no rate entry -----------
# (v0.20.1 requirement F.4)

def _states_derived_figure_is_a_lower_bound(text: str) -> bool:
    low = " ".join(text.lower().split())
    return (
        "lower bound" in low
        and "derived" in low
        and "no rate entry" in low
        and "observable" in low
        # the per-hat observable: a `byPhase` bucket with tokens and no
        # `costDerivedUSD` of its own (plus the marker when it is set)
        and "byphase" in low
        and "costderivedusd" in low
        and "coststatus" in low
        # the per-model observable, and the correction that the published
        # `priceTables` figure is a COUNT and cannot answer per model
        and "rate_for" in low
        and "pricetables.tables[*].models" in low
        and "count" in low
    )


def test_api_doc_states_a_derived_figure_is_a_lower_bound_with_no_rate_entry():
    text = API_DOC.read_text()
    assert _states_derived_figure_is_a_lower_bound(text), (
        "docs/api.md no longer states that a `~$\u2026 derived` figure is a "
        "lower bound when a hat's model has no rate entry, and names the "
        "observable a reader uses to tell (v0.20.1 requirement F.4)")


def test_derived_lower_bound_check_would_catch_a_missing_statement():
    unrelated = (
        "The hub renders decisions Python made and never applies a "
        "response it did not ask for."
    )
    assert not _states_derived_figure_is_a_lower_bound(unrelated)
    # missing the "observable" clause alone must still fail -- the criterion
    # requires naming HOW a reader tells, not just that it can happen.
    assert not _states_derived_figure_is_a_lower_bound(
        "A derived figure is a lower bound when a hat's model has no rate "
        "entry in either pricing table.")
    # naming only `priceTables[*].models` (an integer count) is NOT naming a
    # usable observable -- that is the defect this task's second attempt fixed
    assert not _states_derived_figure_is_a_lower_bound(
        "A derived figure is a lower bound when a hat's model has no rate "
        "entry in either table; the observable a reader uses to tell is "
        "the model's absence from `GET /config`'s `pricing.models` and "
        "`priceTables[*].models`.")
    assert _states_derived_figure_is_a_lower_bound(
        "A derived figure is a lower bound when a hat's model has no rate "
        "entry in either table. The observable: the hat's own byPhase "
        "bucket carries tokens but no costDerivedUSD (and costStatus "
        "partial/unknown when the gap was marked); per model, "
        "pricing_map().rate_for(id) is None, because "
        "priceTables.tables[*].models is only an integer count.")


def test_the_observables_the_derived_lower_bound_passage_names_are_real():
    """The doc's two observables have to WORK, not just be mentioned.

    This is the half the first attempt at requirement F.4 missed: it named
    `priceTables[*].models` as the per-model lookup, and that field is an
    integer count, so a reader could not look a model id up against it. The
    assertions below pin each documented observable against the code that
    produces it, so a doc passage naming a non-answer fails here.
    """
    from ralphd.engine import pricing_aws, state

    # 1. the published `priceTables` figure really is a COUNT, not a listing --
    #    so the doc is right to send a reader elsewhere for per-model coverage
    assert isinstance(pricing_aws.staleness()["models"], int)
    assert pricing_aws.staleness()["models"] == len(pricing_aws.RATES)

    # 2. `rate_for` DOES answer per model id: None for an uncovered id (the
    #    doc's own example), a rate for a covered one, through the alias hop
    priced = pricing_aws.pricing_map()
    assert priced.rate_for("openai/gpt-6-astra-pro") is None
    assert priced.rate_for("aigw-openai/openai.gpt-6-astra-pro") is None
    assert priced.rate_for("aigw-openai/openai.gpt-5.6-sol") is not None

    # 3. the bucket-level observable: an uncovered hat's own bucket ends up
    #    with tokens and no `costDerivedUSD`, and the marked case reads
    #    `unknown` alone / `partial` once mixed with derived money
    no_rate = {"input": 2000, "output": 200, "totalTokens": 2200,
               "costPriced": False, "costDerived": False}
    hat_bucket = LoopSupervisor._merge_usage({}, dict(no_rate))
    assert hat_bucket["totalTokens"] == 2200
    assert "costDerivedUSD" not in hat_bucket
    assert hat_bucket["costStatus"] == "unknown"
    assert state.format_cost(hat_bucket) == state.COST_UNAVAILABLE

    total = LoopSupervisor._merge_usage(
        {}, {"input": 1000, "output": 100, "totalTokens": 1100,
             "costPriced": False, "costDerived": True, "costDerivedUSD": 0.45})
    assert total["costStatus"] == "derived"
    assert state.format_cost(total) == "~$0.45 derived"
    LoopSupervisor._merge_usage(total, dict(no_rate))
    assert total["costStatus"] == "partial"
    assert state.format_cost(total) == "~$0.45 derived, partial (rest unavailable)"


# --- `unreviewed`: every writer the engine has, no "exactly N" the code
# --- contradicts (review cure cure-01-02) ----------------------------------

def _api_verdict_comment() -> str:
    return next(line for line in API_DOC.read_text().splitlines()
                if '"verdict": null,' in line)


def test_api_doc_unreviewed_enumerates_all_three_writers():
    text = _api_verdict_comment()
    assert "exactly two" not in text
    assert "exactly three cases" in text
    # (a) review's contract ladder exhausted
    assert "review never produced a parseable contract payload" in text
    # (b) the peer verdict gate had no verdict after retries
    assert "verdict_gate: no verdict" in text
    # (c) the review hat itself had no verdict after retries, both variants
    assert "review: no verdict: output truncated" in text
    assert "review: no verdict: empty reply" in text
    # with budget left it no longer parks (0.35's `pauseDetail.hat: "review"`):
    # it is asked again under the outage budget (v0.36 F.3; covering nodes in
    # tests/test_stop_routing_faults.py)
    assert 'pauseDetail.hat' not in text
    assert "review is instead asked again under the same outage budget" in text


def test_every_doc_counts_the_unreviewed_writers_as_three():
    spec = (REPO_ROOT / "SPEC.md").read_text()
    tech = (REPO_ROOT / "docs" / "solution-tech-spec.md").read_text()
    flat_tech = " ".join(tech.split())
    assert "written by exactly THREE cases, all in" in spec
    assert "both in `_finish_tail_unverified`" not in spec
    assert "`unreviewed` is written in three cases" in flat_tech
    assert "exactly two cases" not in API_DOC.read_text()


def test_unreviewed_writers_in_code_match_the_documented_three():
    # the reasons the engine can attach to an `unreviewed` verdict: the
    # ladder-exhaustion reason, and the shared judge no-verdict note (gate
    # and review) -- each wording the docs name exists in the code
    src = (REPO_ROOT / "src" / "ralphd" / "engine" / "loop.py").read_text()
    assert "review never produced a parseable contract" in src
    assert "_judge_no_verdict_unreviewed = f\"{hat}: {wording}\"" in src
    for wording in ("no verdict: output truncated", "no verdict: empty reply"):
        assert wording in src


# --- review no-verdict routing in the technical spec (cure-01-01-2) ---------

def _flat_tech() -> str:
    return " ".join(
        (REPO_ROOT / "docs" / "solution-tech-spec.md").read_text().split())


def test_tech_spec_scopes_review_contract_unrepaired_to_a_non_empty_reply():
    # the finding's own site: the status/verdict paragraph
    flat = _flat_tech()
    assert ("never produced a readable verdict from a reply that was not empty"
            in flat)
    assert ("its contract ladder was exhausted on replies that were all empty"
            in flat)
    # the old overbroad / length-only wording is gone
    assert "review hat itself was cut off (`stopReason: length`, no text) on every attempt" not in flat
    assert "the verdict claim itself is still unreadable. The approach verdict" not in flat


def test_tech_spec_reading_the_verdict_routes_empty_replies_to_the_retry_and_park():
    # the "Reading the verdict" bullet and the diagram. v0.36 F.3 retired the
    # `judge_no_verdict` park: a review with no verdict after every retry is
    # an infra fault under the outage budget (engine coverage:
    # tests/test_stop_routing_faults.py), so the doc names that route and
    # no longer the park.
    flat = _flat_tech()
    # task 013: the empty-reply case is "not this fault" (a hold is a stop)
    assert "is not this fault: review is re-dispatched" in flat
    assert "is not this hold" not in flat
    assert "it takes the same outage-budget route" in flat
    assert "pauseDetail.reason: judge_no_verdict" not in flat
    assert "No approach verdict is recorded in that case." in flat
    assert "verdict unreadable, reply not empty" in flat
    assert "all replies empty" in flat


def test_tech_spec_other_mentions_of_the_ladder_hold_and_unreviewed_agree():
    # sites the finding did not list: the pause-reasons bullet and the
    # final-outcomes list
    # v0.36 F.3: the two ladder exhaustions and the judge no-verdict are
    # outage-budget infra faults, never pauses (engine coverage:
    # tests/test_stop_routing_faults.py).
    flat = _flat_tech()
    assert ("(review's contract ladder exhausted on a non-empty reply) and a "
            "judge no-verdict" in flat)
    assert ("are infra faults under the outage budget: the hat is asked again "
            "after each backoff, and a spent budget ends the run `failed`, "
            "verdict `unreviewed`. None of them stops the run for the operator." in flat)
    assert "None of them pauses." not in flat
    assert ("pause when review's contract ladder exhausts on a non-empty reply"
            not in flat)
    assert "A ladder exhausted on empty replies is retried and then parks" not in flat
    assert "or no verdict at all after every retry, or the peer verdict gate" in flat


# cure-01-05 (v0.41 A, Definition of Done 7): the routing descriptions and diagrams
# distinguish an unreachable plan (a dead end, never reviewed) from a reviewable plan.

_ROUTING_DOCS = (
    "SPEC.md", "docs/solution-tech-spec.md", "docs/architecture.md",
    "docs/cli.md", "docs/api.md", "README.md",
)
_NEVER_REVIEWED = re.compile(
    r"(?:never|not) (?:reviewed|taken|for `review`|enters? review|sent to)|no longer taken|"
    r"is not taken|never reaches review|not reviewed", re.I)


def _paragraphs(rel: str):
    text = (REPO_ROOT / rel).read_text()
    for para in re.split(r"\n\s*\n", text):
        yield " ".join(para.split())


def test_no_routing_flowchart_edge_sends_an_unreachable_plan_to_review():
    # the tech spec's lifecycle flowchart: every edge into Review from Work is a
    # reviewable plan, and the unreachable one goes to dead-end handling
    text = (REPO_ROOT / "docs" / "solution-tech-spec.md").read_text()
    chart = text.split("```mermaid\nflowchart TD\n    Start[\"New run or resume\"]")[1]
    chart = chart.split("```")[0]
    into_review = [ln for ln in chart.splitlines()
                   if re.search(r"Work\s*-->\|.*\|\s*Review\[", ln)]
    assert into_review, "the flowchart lost its Work -> Review edge"
    for ln in into_review:
        assert not re.search(r"doomed|unreachable|blocked(?! with)", ln), ln
    dead_end = [ln for ln in chart.splitlines()
                if re.search(r"Work\s*-->\|.*unreachable.*\|\s*DeadEnd\[", ln)]
    assert len(dead_end) == 1, dead_end
    assert not re.search(r"DeadEnd\s*-->.*Review", chart)


@pytest.mark.parametrize("rel", _ROUTING_DOCS)
def test_every_paragraph_naming_the_doomed_edge_says_it_is_not_taken(rel):
    # the declared doomed_plan_unverifiable edge may be named, never as a live route
    for para in _paragraphs(rel):
        if "doomed_plan_unverifiable" not in para:
            continue
        if para.startswith("|") or "worker --> review" in para:  # generated table/diagram
            continue
        assert re.search(r"declared|no longer|never taken|stays", para), para[:200]


@pytest.mark.parametrize("rel", _ROUTING_DOCS)
def test_no_sentence_sends_an_unreachable_plan_to_review(rel):
    # a sentence that names the unreachable plan beside whole-result review must say the plan
    # is not reviewed (or only describe the exit it is about to take)
    for para in _paragraphs(rel):
        if para.startswith("|"):
            continue
        for sentence in re.split(r"(?<=\.)\s+", para):
            if not re.search(r"`unreachable`|unreachable (?:plan|dead end)", sentence):
                continue
            if not re.search(r"\breview\b(?! hat)(?!'s)", sentence):
                continue
            assert (_NEVER_REVIEWED.search(sentence) or "leave for review" in sentence
                    or "towards review" in sentence), sentence[:240]


def test_the_architecture_diagram_note_marks_the_doomed_edge_not_taken():
    text = " ".join((REPO_ROOT / "docs" / "architecture.md").read_text().split())
    assert "`worker --> review : doomed_plan_unverifiable` edge in the diagram above is declared but never taken since v0.41" in text
    assert "a `failed` or `skipped` task is an `unreachable` dead end" in text


# cure-01-05 retry: a route into whole-result review is taken only by a plan with no
# blocked task. Every paragraph that describes a worker exit into `review` (a named
# `worker -> review` guard, or prose routing the plan to review) says so, so no route
# reads as sending an unreachable plan (a petition-held plan with a dead chain beside it,
# say) to review.

_REVIEW_ROUTE_DOCS = _ROUTING_DOCS + ("docs/tutorial.md",)
_REVIEW_ROUTE = re.compile(
    r"(?:goes|go|routed|routes|routing|straight|hands the run|(?<!re-)enters|leave for) "
    r"(?:straight )?(?:to |into )?(?:`review`|review\b)"
    r"|`(?:petition_held_no_task_bound|blocked_with_failures|unsatisfiable_and_nothing_left)`",
    re.I)
_BLOCKED_EXCLUSION = re.compile(
    r"blocked task|unreachable|blocked behind|waiting behind|no task blocked|"
    r"task is blocked|task blocked", re.I)


@pytest.mark.parametrize("rel", _REVIEW_ROUTE_DOCS)
def test_every_review_route_paragraph_excludes_a_plan_with_a_blocked_task(rel):
    for para in (REPO_ROOT / rel).read_text().split("\n\n"):
        flat = " ".join(para.split())
        if not flat or flat.startswith(("|", "<!--")) or "```" in para:
            continue  # generated tables, markers and diagrams are checked below
        if _REVIEW_ROUTE.search(flat):
            assert _BLOCKED_EXCLUSION.search(flat), flat[:300]


def test_the_petition_held_route_to_review_names_the_unreachable_exception():
    # review's finding: the petition-held route went "straight to review" unqualified
    for rel in ("SPEC.md", "docs/solution-tech-spec.md"):
        for para in (REPO_ROOT / rel).read_text().split("\n\n"):
            flat = " ".join(para.split())
            if re.search(r"petition-held route|hold on a state a deferred VERIFIED", flat):
                assert re.search(r"blocked task[^.]*`unreachable`|`unreachable`[^.]*never",
                                 flat), (rel, flat[:300])


def test_the_lifecycle_flowchart_review_edge_excludes_a_waiting_task():
    text = (REPO_ROOT / "docs" / "solution-tech-spec.md").read_text()
    chart = text.split("```mermaid\nflowchart TD\n    Start[\"New run or resume\"]")[1]
    chart = chart.split("```")[0]
    into_review = [ln for ln in chart.splitlines()
                   if re.search(r"Work\s*-->\|.*\|\s*Review\[", ln)]
    assert into_review
    for ln in into_review:
        assert "petition-held" in ln  # the edge names the petition-held route ...
        assert re.search(r"no task waiting behind a failed or skipped one", ln), ln


def test_the_architecture_note_limits_the_generated_review_edges():
    # the generated diagram draws petition_held_no_task_bound -> review unqualified; the
    # note under it says a plan holding a blocked task takes none of those edges
    text = " ".join((REPO_ROOT / "docs" / "architecture.md").read_text().split())
    note = text.split("<!-- END GENERATED TRANSITION DIAGRAM -->")[1][:900]
    assert "`petition_held_no_task_bound` among them" in note
    assert "takes none of them and is never reviewed" in note


# cure-01-05 retry 2: the plan can become unreachable after the worker's exit check (an
# operator status ruling applied while the run is parked), and a released park enters
# `review` or the peer verdict gate directly. Every description of re-entering a judge,
# or of a changed state key dispatching it, names the blocked-task check that comes
# first, so no paragraph reads as judging a plan the change left unreachable.

_JUDGE_REENTRY = re.compile(
    r"re-enters? (?:the )?(?:`review`|review\b|`verdict_gate`|the gate|the judge|the review)"
    r"|(?<!re-)dispatches the (?:review|gate)\b"
    r"|changed (?:key|HEAD)[^.]*dispatch",
    re.I)


def _paragraphs_and_rows(text: str):
    for para in text.split("\n\n"):
        if "```" in para:
            continue
        if para.lstrip().startswith("|"):
            yield from para.splitlines()  # a table row is its own unit
        else:
            yield " ".join(para.split())


@pytest.mark.parametrize("rel", _REVIEW_ROUTE_DOCS)
def test_every_judge_reentry_paragraph_names_the_blocked_task_check(rel):
    for unit in _paragraphs_and_rows((REPO_ROOT / rel).read_text()):
        if unit.startswith("<!--") or "`review` | review |" in unit:
            continue  # generated transition-table rows
        if _JUDGE_REENTRY.search(unit):
            assert _BLOCKED_EXCLUSION.search(unit), (rel, unit[:300])


def test_the_changed_key_sentences_name_the_unreachable_exception():
    # review's finding: these three said a changed key dispatches the review, unqualified
    for rel, anchor in (("SPEC.md", "A changed HEAD, or a changed status of any task"),
                        ("docs/solution-tech-spec.md", "A changed HEAD or a changed task status"),
                        ("docs/cli.md", "a changed key dispatches the review")):
        flat = " ".join((REPO_ROOT / rel).read_text().split())
        tail = flat[flat.index(anchor):][:500]
        assert re.search(r"blocked task|waiting behind a failed or skipped", tail), (rel, tail)
        assert re.search(r"unreachable|dead end", tail), (rel, tail)


def test_the_dead_end_definition_checks_every_entry_into_a_judge():
    for rel in ("SPEC.md", "docs/solution-tech-spec.md"):
        flat = " ".join((REPO_ROOT / rel).read_text().split())
        para = flat[flat.index("**Dead ends (v0.41 A).**"):][:3000]
        assert re.search(r"entry into `review`|enters `review`", para), rel
        assert "peer verdict gate" in para, rel
        assert "released park" in para, rel
        assert "`unreachable_not_reviewed`" in para, rel
        assert re.search(r"before the review state key", para), rel


def test_the_lifecycle_flowchart_sends_a_judge_entered_with_a_blocked_task_to_dead_end():
    text = (REPO_ROOT / "docs" / "solution-tech-spec.md").read_text()
    chart = text.split("```mermaid\nflowchart TD\n    Start[\"New run or resume\"]")[1]
    chart = chart.split("```")[0]
    for judge in ("Review", "Gate"):
        exits = [ln for ln in chart.splitlines()
                 if re.match(rf"\s*{judge}\s*-->\|.*\|\s*DeadEnd\b", ln)]
        assert exits and all("blocked" in ln for ln in exits), judge


# -- cure-01-01-2 retry 2: the tasks stamp rides the replacement that commits --
# -- the record: statuses and moment land together, before the view refresh ---

_STAMP_DOCS = (("SPEC.md", "`deferredBehindSatisfiedAt`, read from the clock"),
               ("docs/solution-tech-spec.md", "stamped on the record as `deferredBehindSatisfiedAt`"),
               ("docs/api.md", "recorded on the task as `deferredBehindSatisfiedAt`"))


@pytest.mark.parametrize("rel,anchor", _STAMP_DOCS, ids=[r for r, _ in _STAMP_DOCS])
def test_the_tasks_stamp_docs_name_the_first_landing_written_before_the_refresh(rel, anchor):
    # the code: `privsep._write_protected_once` calls the `on_record_commit`
    # callback after the record's temp file is written and before the one
    # `os.replace` that commits it (retried attempts after a landing do not),
    # asks it again after each rewrite of the temp file that carries the
    # stamp (018: `Loop._trigger_crossed_since_stamp` restamps while a bound
    # or an accepted request fell after the stamp), and refreshes the view
    # only after that replacement
    flat = " ".join((REPO_ROOT / rel).read_text().split())
    near = flat[max(0, flat.index(anchor) - 300):][:2600]
    assert re.search(r"(same|that same) replacement", near), (rel, near)
    assert re.search(r"together or not at all", near), (rel, near)
    assert re.search(r"repair-and-retry", near), (rel, near)
    assert re.search(r"view refresh comes after the replacement", near), (rel, near)
    assert re.search(r"record_write", near), (rel, near)
    assert re.search(r"commit boundary", near), (rel, near)
    assert re.search(r"temp file (is )?(being )?(was being )?(rewritten|written)", near), (rel, near)
    assert re.search(r"(read|asked) again after", near), (rel, near)
    assert re.search(r"bound reached while (that|the) temp file", near), (rel, near)
    assert re.search(r"never predates the (record's )?landing by a stretch in which a trigger", near), (rel, near)
    assert not re.search(r"then written again|and written again|stamped write"
                         r"|by more than (that|the record's) last temp-file write", near), (rel, near)


@pytest.mark.parametrize("rel,anchor", _STAMP_DOCS, ids=[r for r, _ in _STAMP_DOCS])
def test_the_tasks_stamp_docs_name_both_record_write_fault_outcomes(rel, anchor):
    # the code: a RecordWriteFault raised before any replacement of the record
    # landed leaves the record as it was (statuses pending, no stamp); one
    # raised by the repair-and-retry after a landing leaves what landed
    # (test_deferred_until_poller.py::test_failed_replacements_never_leave_
    # satisfaction_without_its_moment, ::test_a_failed_retry_after_a_landing_
    # keeps_the_landed_satisfaction_and_moment)
    flat = " ".join((REPO_ROOT / rel).read_text().split())
    near = flat[max(0, flat.index(anchor) - 300):][:2600]
    assert re.search(r"before any replacement landed[^.;]*committed neither", near), (rel, near)
    assert re.search(r"replacement landed[^.;]*repair-and-retry[^.;]*failed[^.;]*keeps both", near), (rel, near)
    # never the one unconditional outcome the docs stated before 018
    assert not re.search(r"a write ending in a `record_write` fault committed neither", near), (rel, near)


# cure-01-01-5 (v0.41 G, Definition of Done 7): the orderingOnly row states where a plan
# left unreachable by a dead ordering dependency goes -- dead-end handling, never review.

def _ordering_only_row() -> str:
    rows = [ln for ln in (REPO_ROOT / "SPEC.md").read_text().splitlines()
            if ln.startswith("| `tasks[].orderingOnly`")]
    assert len(rows) == 1, rows
    return " ".join(rows[0].split())


def test_ordering_only_row_routes_an_unreachable_plan_to_dead_end_handling():
    row = _ordering_only_row()
    assert "failed or skipped ordering dependency" in row
    assert "leaves the plan unreachable after the record is re-opened" in row
    assert "leads to dead-end handling" in row
    assert "`unreachable` dead end" in row


def test_ordering_only_row_excludes_whole_result_review():
    row = _ordering_only_row()
    assert "never to whole-result review" in row
    assert "not reviewed under either `dead_end` setting" in row
    # the retired review route must not be stated as live
    assert "routes the approach to `review`" not in row
    assert "for a verdict" not in row


@pytest.mark.parametrize("rel", ("docs/solution-tech-spec.md", "docs/architecture.md"))
def test_no_ordering_only_paragraph_routes_a_dead_dependency_to_review(rel):
    # the same rule in the other docs naming orderingOnly: never a live review route
    seen = 0
    for para in _paragraphs(rel):
        if "orderingOnly" not in para and "ordering-only" not in para:
            continue
        seen += 1
        assert not re.search(r"(?:routes?|sent|goes|takes?) (?:the (?:approach|plan) )?"
                             r"(?:to|for) `?review", para), para
    assert seen


def test_no_spec_paragraph_pairs_a_dead_ordering_edge_with_review_as_a_live_route():
    # any SPEC paragraph naming both the ordering-only edge and the doomed-plan net
    # either carries the dead-end route or says review is excluded
    seen = 0
    for para in _paragraphs("SPEC.md"):
        if "orderingOnly" in para and "_doomed_plan_fault" in para:
            seen += 1
            assert "dead-end handling" in para and "never to whole-result review" in para
    assert seen


# cure-01-01-11 (v0.41 G, Definition of Done 7; operator steer 007, GH #355): the
# startup re-assertion guarantee states exactly two cases and never promises restored
# directory metadata or a restored effective uid after a refused or interrupted
# privilege transition. The code: `privsep._restore_after_failed_drop` and
# `privsep._put_back_directories` only try, for up to three immediate attempts, and
# test_deferred_until_poller.py::test_a_refused_privilege_drop_still_restores_the_
# directory[drop-refused-for-good] expects the agent uid NOT to be restored.

_STARTUP_DOCS = [
    ("SPEC.md", "What a failed re-assertion leaves on the"),
    ("docs/solution-tech-spec.md", "What a failed re-assertion leaves on the directory"),
]


def _startup_guarantee(rel: str, anchor: str) -> str:
    flat = " ".join((REPO_ROOT / rel).read_text().split())
    at = flat.index(anchor)
    return flat[max(0, at - 2200):at + 3200]


@pytest.mark.parametrize("rel,anchor", _STARTUP_DOCS, ids=[r for r, _ in _STARTUP_DOCS])
def test_the_startup_reassertion_docs_state_exactly_the_two_cases(rel, anchor):
    near = _startup_guarantee(rel, anchor)
    assert "comes in exactly two cases" in near, (rel, near)
    case_a = near[near.index("(a) A refused chown or chmod"):near.index("(b) A refused or interrupted")]
    assert "with privilege transitions working" in case_a, (rel, case_a)
    assert re.search(r"mounted and unmounted|with or without a record mount", case_a), (rel, case_a)
    assert re.search(r"owner, group and mode", case_a), (rel, case_a)
    case_b = near[near.index("(b) A refused or interrupted privilege transition"):]
    assert re.search(r"`?setresuid`?(/| or )`?setresgid`?", case_b), (rel, case_b)
    assert "EAGAIN" in case_b and "EINTR" in case_b, (rel, case_b)
    assert re.search(r"metadata may be left partly changed", case_b), (rel, case_b)
    assert re.search(r"effective uid may be left at root", case_b), (rel, case_b)
    assert "GH #355" in case_b, (rel, case_b)
    assert re.search(r"before any supervisor or planner", case_b), (rel, case_b)
    assert re.search(r"exactly one resumable `record_write` fault", case_b), (rel, case_b)
    assert re.search(r"both task copies[^.]*byte for byte as they were", case_b), (rel, case_b)
    assert re.search(r"once privilege is available", case_b), (rel, case_b)


@pytest.mark.parametrize("rel,anchor", _STARTUP_DOCS, ids=[r for r, _ in _STARTUP_DOCS])
def test_the_startup_reassertion_docs_promise_no_restore_after_a_refused_transition(rel, anchor):
    near = _startup_guarantee(rel, anchor)
    # the promises the docs made before steer 007, none of which a test proves in general
    for promise in (
        r"the uid boundary is restored",
        r"the engine is back at the agent uid",
        r"the engine left at the agent uid",
        r"original owner,? group and mode back all the same",
        r"as soon as privilege is available again",
        r"retried until it reads back",
        r"the drop closing its window refused\) after the first one succeeded, the mount gets back",
        r"refused at the windows that look for the mounted record[^.]*puts back the same saved metadata",
    ):
        assert not re.search(promise, near), (rel, promise)
    case_b = near[near.index("(b) A refused or interrupted privilege transition"):]
    case_b = case_b[:case_b.index("GH #355")]
    # case (b) names the restore only as an attempt
    assert re.search(r"tr(y|ies) to put the saved", case_b), (rel, case_b)
    assert not re.search(r"\b(is|are) put back\b|\bgets? (back|its original)", case_b), (rel, case_b)


def test_spec_qualifies_the_untouched_directory_metadata_of_a_denied_start():
    # beyond the finding: the earlier SPEC sentence about a denied re-assertion promises
    # nothing about the directory's own metadata and defers to the two cases, since
    # neither a refused transition (b) nor a refusal outlasting the rollback (a) keeps it
    flat = " ".join((REPO_ROOT / "SPEC.md").read_text().split())
    at = flat.index("A re-assertion that is denied, or a record directory that cannot even be inspected")
    sentence = flat[at:flat.index("Such a start hands back", at)]
    assert "What it leaves on the record's directory is set out in the two cases below" in sentence, sentence
    assert not re.search(r"its directory's owner and mode", sentence), sentence


# cure-01-01-11, third attempt (its verifier at d5ff2d3f1): with privilege transitions
# working, a filesystem refusal can outlast the rollback's three passes (the second
# repair's chmod and every restoring chmod denied), leaving the mount at its first
# repair's 0700. Case (a) promises the pre-start metadata only for a refusal that clears
# within the passes. The code: test_deferred_until_poller.py::test_a_refusal_that_
# outlasts_the_rollback_leaves_metadata_but_one_fault (three cases).

@pytest.mark.parametrize("rel,anchor", _STARTUP_DOCS, ids=[r for r, _ in _STARTUP_DOCS])
def test_case_a_promises_the_metadata_only_for_a_refusal_the_rollback_outlasts(rel, anchor):
    near = _startup_guarantee(rel, anchor)
    case_a = near[near.index("(a) A refused chown or chmod"):near.index("(b) A refused or interrupted")]
    assert re.search(r"refusal that clears within those passes[^.]*pre-start", case_a), (rel, case_a)
    # a refusal that outlasts the passes can leave a per-field mix (an independent probe ended at
    # root ownership with the pre-start mode), so the docs promise nothing beyond the read-back
    assert re.search(r"refusal that outlasts them[^.]*can leave a mix", case_a), (rel, case_a)
    assert re.search(r"each field a pass did put back keeps its pre-start value", case_a), (rel, case_a)
    assert re.search(r"each field still\s+refused keeps what the failed step left", case_a), (rel, case_a)
    assert not re.search(r"leaves the directory\s+as\s+the failed step left it", case_a), (rel, case_a)
    assert "unconfirmed restore is logged" in case_a, (rel, case_a)
    assert re.search(r"metadata is not guaranteed then", case_a), (rel, case_a)
    # the unconditional promises the docs made before this attempt
    for promise in (r"the directory gets back the owner, group and mode it had before",
                    r"the pre-start owner, group and mode are put back"):
        assert not re.search(promise, case_a), (rel, promise)


# ---------------------------------------------------------------------------
# PRD v0.42 requirement B.1: SPEC 4.1/4.3 keep task TERMINALITY apart from
# COMPLETION BLOCKING, and name the current plan_complete predicate. The
# classifications are read off the live constants, never restated here.

def _spec_block(start: str, end: str) -> str:
    text = (REPO_ROOT / "SPEC.md").read_text(encoding="utf-8")
    head = text.index(start)
    return text[head:text.index(end, head)]


def test_spec_4_1_classifies_each_status_by_terminality_and_by_completion_blocking():
    from ralphd.engine import state

    block = _spec_block("**Terminal is not the same as completion-blocking.**",
                        "`planning` runs once per approach")
    flat = " ".join(block.split())
    # the two tuples are named, and the terminal list is the live one
    assert "`TASK_TERMINAL_STATUSES`" in flat and "`TASK_COMPLETION_NONBLOCKING_STATUSES`" in flat
    assert ", ".join(f"`{s}`" for s in state.TASK_TERMINAL_STATUSES) in flat
    for status in state.TASK_COMPLETION_NONBLOCKING_STATUSES:
        terminal = status in state.TASK_TERMINAL_STATUSES
        words = f"`{status}` is {'terminal' if terminal else 'not terminal'} and does not block"
        assert words in flat, words
    # a terminal status that still blocks: failed, and an unsettled petitioned task
    assert "`failed` is terminal and blocks" in flat
    assert "`petitioned` is terminal and, while unsettled, blocks `_outstanding_for_completion` " \
           "but not `_review_ready_blockers()`" in flat
    # the phase table row repeats none of the old "not terminal" claim about a superseded parent
    table = _spec_block("| `worker` | `worker.md`", "| `verify` | `task-verify.md`")
    assert "`superseded` forced-split parent (terminal" in table
    assert "`awaiting-validation` (not terminal, not done, never blocks)" in table


def test_spec_4_3_names_review_ready_blockers_as_the_current_plan_complete_predicate():
    block = _spec_block("**The worker's own whole-plan contract",
                        "**Task 003 (#166)")
    flat = " ".join(block.split())
    assert "`LoopSupervisor._review_ready_blockers(tasks_doc)`" in flat
    assert "the CURRENT predicate" in flat
    assert "not the retired marker's check" in flat
    assert "`honoured_complete` cross-check" in flat and "`_outstanding_for_completion(tasks_doc)` directly" in flat
    # unsettled petitions alone go to review; settled ones block nothing at all
    assert "outstanding tasks but no review-ready blocker and no `plan_complete` contract error" in flat
    assert "a settled `petitioned` task" in flat and "blocks nothing" in flat
    # the retired-marker item in the sentinel rules distinguishes the two checks as well
    item = _spec_block("2. **A COMPLETE is cross-checked against `tasks.json`",
                       "Both rules exist because")
    assert "The retired marker's `honoured_complete` read `_outstanding_for_completion()`" in " ".join(item.split())
    assert "The current `plan_complete` check reads `_review_ready_blockers()`" in " ".join(item.split())


# ---------------------------------------------------------------------------
# PRD v0.42 D: park instructions, waiver diagrams and the mutation ENOSPC rule
# read against the live behaviour (a stored waiver is withheld while a
# petition is unruled; abort ends a park with no answer; a reopen releases
# only a park that names the task; all four special parks take --note-file; typed ENOSPC
# under a matching xfail is infrastructure whatever pytest's exit status).

def _doc(rel: str) -> str:
    return " ".join((REPO_ROOT / rel).read_text(encoding="utf-8").split())


def test_solution_tech_spec_waiver_edges_name_the_unruled_petition_exception():
    import re

    text = (REPO_ROOT / "docs/solution-tech-spec.md").read_text(encoding="utf-8")
    edges = re.findall(r"^\s*Waived -->\|\"?([^|]*?)\"?\|", text, flags=re.M)
    # four edges: a yes and a no in each of the two diagrams
    assert len(edges) == 4, edges
    yes = [e for e in edges if e.startswith("yes")]
    no = [e for e in edges if e.startswith("no")]
    assert len(yes) == 2 and len(no) == 2, edges
    for edge in yes:
        assert "no petition left unruled" in edge, edge
    for edge in no:
        assert "petition is unruled" in edge and "waivers withheld" in edge, edge
    assert not any(e.strip() == "yes" for e in edges)


def test_park_docs_describe_abort_reopen_and_the_refused_tasks_json_edit():
    cli = _doc("docs/cli.md")
    # abort leaves an awaiting_input run with no answer and no timeout
    assert "`ralphctl abort` also leaves it, ending the run `aborted` with no answer and no timeout" in cli
    assert "the one way to leave that state" not in cli
    # a direct tasks.json edit is never the repair
    assert "an edit of the run dir's `tasks.json` is ignored and restored, never a repair" in cli
    assert "or an edit of the tasks it names" not in cli
    # a reopen of a held task releases the park itself; a ruling needs a separate answer
    assert ("a reopen of a held task, one `inputQuestion.heldTasks` names, releases the park itself, "
            "with no `answer`, while a reopen of any other task leaves the run parked") in cli
    spec = _doc("SPEC.md")
    assert ("a reopen of a held task (one `inputQuestion.heldTasks` names) releases the park itself, "
            "a reopen of any other task leaves it parked") in spec
    api = _doc("docs/api.md")
    assert ("its `POST /reopen` releases the park itself and needs no `answer`; "
            "a reopen of any other task leaves the park held") in api
    spec = _doc("SPEC.md")
    assert "`ralphctl abort <run>` ends the run `aborted` without any answer" in spec
    assert "the first two only record a ruling" in spec
    api = _doc("docs/api.md")
    assert "`POST /abort` ends a parked run `aborted` with no answer and no input timeout" in api


def test_cli_answer_lists_all_four_note_aware_special_parks_and_the_ruling_outcome():
    cli = _doc("docs/cli.md")
    assert "one of four non-findings parks" in cli and "all four take `--note-file`" in cli
    assert "one of three non-findings parks" not in cli
    for kind in ("`inputQuestion.kind: secret`", "`inputQuestion.kind: petition_hold`",
                 "`inputQuestion.kind: dead_end`", "`inputQuestion.kind: verified_unchanged`"):
        assert kind in cli, kind
    # every one of the four ends its answer text with the recorded-ruling and held-refusal outcome
    outcome = ("is recorded as a ruling under `rulings/` once the answer is accepted, and the output names it "
               "(`rulingFile`; the same key in `--json`); a note that cannot be recorded is refused with the park "
               "still held, never dropped")
    assert cli.count(outcome) >= 3
    assert "a `--note-file` with it is recorded as a ruling (`rulingFile`) once the scan is clean" in cli
    assert "a note that cannot be recorded refuses the answer with the park held" in cli


def test_ci_docs_state_typed_enospc_under_a_matching_xfail_is_infrastructure_with_exit_zero():
    ci = _doc("docs/ci.md")
    assert "typed `ENOSPC` in a matching `xfail`, pytest exiting 0" in ci
    assert "`infrastructure`, never a survivor or a killed mutant" in ci
    assert "infrastructure (exit status 75)" in ci
    assert "typed `ENOSPC` there makes the run `infrastructure` even though pytest exits 0, for the clean pass and for mutant scoring alike" in ci
    assert "under a domain exception the marker names" not in ci


# A reopen releases only the park that names the reopened task
# (`LoopSupervisor._release_park_for_reopened`: `inputQuestion.tasks` on a
# `dead_end` park, `inputQuestion.heldTasks` on a `petition_hold` park); any
# other reopen is applied and the run stays parked. Every document that says a
# reopen releases a park says which park, and none says "matching" unqualified.

_REOPEN_DOCS = ("SPEC.md", "docs/cli.md", "docs/api.md", "docs/solution-tech-spec.md",
                "skills/ralphd/SKILL.md", "README.md")


def test_every_reopen_release_passage_names_the_park_the_task_must_be_named_by():
    for rel in _REOPEN_DOCS:
        text = _doc(rel)
        assert "matching reopen" not in text, rel
        assert "a matching `amend --reopen`" not in text, rel
        assert "A matching `--reopen`" not in text, rel
        assert "the park it caused is released by the reopen itself" not in text, rel
        assert "releases a dead-end or petition-hold park it caused" not in text, rel
        assert "which releases the park itself)" not in text, rel
    cli = _doc("docs/cli.md")
    assert ("A reopen releases the park itself only when the reopened task is one `inputQuestion.tasks` "
            "names; a reopen of any other task is applied but leaves the run parked.") in cli
    spec = _doc("SPEC.md")
    assert ("releases the park itself, with the same `input.answered` event and no answer, only when the "
            "reopened task is one `inputQuestion.tasks` names; a reopen of any other task is applied but "
            "leaves the run parked") in spec
    api = _doc("docs/api.md")
    assert ("A `POST /reopen` that applies a reopen of a task `inputQuestion.tasks` names releases the park "
            "itself and needs no `answer`; a reopen of any other task leaves the run parked.") in api
    skill = _doc("skills/ralphd/SKILL.md")
    assert "reopening a task the park does not name leaves the run parked" in skill
    assert ("a park that names it in `inputQuestion.heldTasks` is released by the reopen itself, while a "
            "reopen of a task the park does not name leaves it held") in _doc("docs/solution-tech-spec.md")
    assert ("releases a dead-end or petition-hold park that names it (a park that does not name it stays "
            "parked)") in _doc("README.md")


def test_dead_end_park_exits_name_abort_and_the_budget_edge_park_holds_until_any_exit():
    spec = _doc("SPEC.md")
    assert "a dead-end park reached there holds until it is answered" not in spec
    assert ("a dead-end park reached there is taken and holds in `awaiting_input` like any other: it is left "
            "by `ralphctl answer <run>`, by an applied `amend --reopen` of a task the park names, or by "
            "`ralphctl abort <run>`, which ends the run `aborted` with no answer") in spec
    assert "leaves the run parked, so an answer still follows it. `ralphctl abort <run>` ends the run `aborted` without an answer." in spec
    assert "a reopen of any other task leaves the run parked. `POST /abort` ends the run `aborted` with no answer." in _doc("docs/api.md")
    assert "a reopen of any other task is applied but leaves the run parked. `ralphctl abort <run>` ends the run `aborted` with no answer." in _doc("docs/cli.md")
    assert "(or `ralphctl abort` it, which needs no answer)" in _doc("skills/ralphd/SKILL.md")


# Whole-set pass over the 0.42 passages: the findings park is left by an answer or by
# abort (never "an answer, nothing else"), a waive-everything answer is refused while a
# petition is unruled, `dead_end` is the fourth non-findings park and a valid
# `inputQuestion.kind`, `answer --note-file` is recorded at all four of them, and a typed
# ENOSPC under a matching xfail fails a mutant run though pytest exits 0.

def test_the_findings_park_is_left_by_an_answer_or_abort_and_a_waive_all_answer_keeps_the_petition_guard():
    spec = _doc("SPEC.md")
    assert "an **answer**, nothing else" not in spec
    assert "an **answer** (or by `abort`, which ends the run, §4.6)" in spec
    assert ("gate or finish -- except that a final review's waive-everything answer is refused, with the "
            "park left held, while a petition put to it is unruled (§4.3)") in spec
    assert ("cleared when the park is answered, released by an applied reopen of a task it names, "
            "or the run is aborted") in _doc("docs/api.md")
    assert "escapable only by an operator hand-editing `tasks.json`" not in _doc("docs/architecture.md")


def test_dead_end_is_the_fourth_non_findings_park_and_its_note_is_recorded_like_the_others():
    spec = _doc("SPEC.md")
    api = _doc("docs/api.md")
    assert "Three `awaiting_input` parks carry no findings" not in spec
    assert "There are three non-findings parks" not in spec
    assert "Four `awaiting_input` parks carry no findings and never expire" in spec
    assert "There are four non-findings parks" in spec
    assert "`\"verified_unchanged\"` \\| `\"dead_end\"`; the four non-findings kinds" in spec
    assert "`\"verified_unchanged\"` or `\"dead_end\"` (v0.41 A;" in api
    assert "The four non-findings kinds never expire" in api
    assert "releases it with no answer, and `ralphctl abort <run>` ends the run `aborted`" in spec
    assert ("at every kind of park (the findings parks and the four that carry no findings: `secret`, "
            "`petition_hold`, `dead_end`, `verified_unchanged`)") in spec


def test_mutant_scoring_docs_name_the_xfail_exit_zero_case_where_they_describe_the_exit_status():
    assert "any exit status but 0, or killed" not in _doc("docs/ci.md")
    assert "fails it even when pytest exits 0" in _doc("docs/ci.md")
    assert "fails the run though pytest exits 0" in _doc("docs/testing.md")
    assert "a failure an `xfail` marker matches included, though pytest then exits 0" in _doc("docs/architecture.md")


# B.3: the engine is the plan's only writer. It replaces the protected record and the run dir's
# `tasks.json` view atomically and reads only the record, so no document may still say the agent
# writes `tasks.json` or that a reader races an agent's rewrite; each instead points a plan change
# at `steer` / `amend --reopen` and names the `plan.external_edit_refused` report.

def test_task_record_docs_say_the_engine_writes_the_record_and_the_view_and_name_the_supported_edits():
    stale = ("is written by the *agent*", "is written by the **agent**", "written by the agent, not the engine",
             "the agent rewrites `tasks.json`", "while an agent rewrites `tasks.json`",
             "an agent's rewrite of `tasks.json`", "the agent's rewrite", "pi's non-atomic rewrite",
             "write tasks.json + notes.md")
    for path in ("SPEC.md", "docs/api.md", "docs/architecture.md", "docs/cli.md", "README.md"):
        text = _doc(path)
        for phrase in stale:
            assert phrase not in text, (path, phrase)
    assert "The engine is the only writer of the plan: `RunDir.write_tasks` replaces the" in _doc("docs/api.md")
    assert "Both endpoints read the protected record, never the view" in _doc("docs/api.md")
    assert "Today the engine is the plan's only writer" in _doc("docs/architecture.md")
    assert "The engine is the plan's only writer: it atomically replaces the protected" in _doc("docs/cli.md")
    assert "**Reading it: unknown is not zero.** The engine is this file's only writer" in _doc("SPEC.md")
    for path in ("SPEC.md", "docs/api.md", "docs/architecture.md", "docs/cli.md"):
        text = _doc(path)
        assert "`ralphctl amend --reopen`" in text and "plan.external_edit_refused" in text, path


# The engine contact, confirmation-range and plan-ownership passages the second 026 verify found
# stale: `amend --reopen` rings the engine with `POST /reopen` (`test_cli_rule.py`); a multi-checkout
# confirmation range comes from the lineage's per-checkout `preCureRepoHeads`; and the engine, not
# the agent, owns `tasks.json` and picks each worker's task (`scheduler.select_next_task`).

def test_docs_name_the_reopen_engine_ring_the_per_checkout_cure_heads_and_the_engine_owned_plan():
    stale = ("only a `--status` ruling asks it", "never edited by the agent (unlike `tasks.json`)",
             "This pick rule lives entirely in the phase prompts", "The worker picks the first",
             "the engine never maintains a second copy of the plan")
    for path in ("SPEC.md", "docs/architecture.md", "docs/cli.md", "docs/solution-tech-spec.md"):
        text = _doc(path)
        for phrase in stale:
            assert phrase not in text, (path, phrase)
    assert "`--reopen`, which rings it once with `POST /reopen`" in _doc("docs/cli.md")
    assert ("or one range per checkout from its `preCureRepoHeads` on a workspace whose root is not itself a"
            " checkout") in _doc("SPEC.md")
    assert "plus `preCureRepoHeads`, one head per checkout" in _doc("docs/solution-tech-spec.md")
    arch = _doc("docs/architecture.md")
    assert "The record is purely a derived cache that only the engine writes" in arch
    assert "Both the pick rule and the `blocked` derivation are engine code" in arch
    assert "The harness picks the task before each worker iteration (`engine.scheduler.select_next_task`)" in _doc(
        "SPEC.md")


# The design invariant, the state tree and the `pauseReason` rows the third 026 petition found stale:
# the protected record is authoritative and `tasks.json` its generated view; abort leaves every park
# without an answer; a matching `amend --reopen` releases a `petition_hold` or `dead_end` by itself
# (`loop._release_park_for_reopened`); and the dead-end park shares `operator_input_needed`.

def _pause_reason_row(rel: str) -> str:
    prefix = "| `pauseReason` |"
    return next(line for line in (REPO_ROOT / rel).read_text(encoding="utf-8").splitlines()
                if line.startswith(prefix))


def test_architecture_invariant_and_state_tree_name_the_protected_plan_as_authoritative():
    import re

    text = (REPO_ROOT / "docs/architecture.md").read_text(encoding="utf-8")
    invariant = " ".join(text.split("Design invariants:\n", 1)[1].split("**The whole-plan claim", 1)[0].split())
    assert "The engine-owned protected plan is the source of truth; `tasks.json` is its view." in invariant
    assert "No agent writes the plan." in invariant
    assert "`plan.external_edit_refused`" in invariant and "restored from the record" in invariant
    assert "The *agent* writes it too" not in invariant
    entry = next(line for line in text.splitlines() if line.startswith("├── tasks.json"))
    assert "engine-generated view of the protected plan record" in entry
    assert "source of truth" not in entry
    assert re.search(r"reported and restored", entry)


def test_pause_reason_rows_describe_abort_reopen_release_and_the_dead_end_park():
    import re

    for rel in ("SPEC.md", "docs/api.md"):
        row = " ".join(_pause_reason_row(rel).split())
        assert "(then a bare `answer`)" not in row, rel
        assert "`amend <task> --reopen --file <ruling>` ruling, continuing at `worker`" in row, rel
        assert "releases the park by itself, with no separate answer" in row, rel
        assert "`ralphctl abort <run>`" in row, rel
        assert "`ralphctl answer <run> --secret-handled` alone" not in row, rel
        assert "`ralphctl answer <run>` alone" not in row, rel
        assert re.search(r"operator_input_needed.{0,200}inputQuestion\.kind: \"dead_end\"", row), rel
        assert "a reopen of" in row and "leaves it held" in row, rel
    secret = " ".join(_pause_reason_row("SPEC.md").split())
    assert "(or ended by `ralphctl abort <run>`, which needs no answer)" in secret
    assert "`ralphctl abort <run>` (`POST /abort`), which needs no answer, ends the run from it" in " ".join(
        _pause_reason_row("docs/api.md").split())


# The fourth 026 petition (cure-01-01-4 retry): no doc may say a ruling releases no park at all, since an
# applied matching `amend --reopen` releases a `petition_hold` or `dead_end` park by itself
# (`loop._release_park_for_reopened`); `approach`/`phase` stay untouched only while the run is parked, since
# an abort from any park is the terminal write with `phase: null`; and the `pauseReason` rows' closed value
# lists name the plan phase's park (`loop.LoopSupervisor.PHASE_GATE_PARK_REASON`).

def test_park_docs_scope_the_ruling_rule_the_abort_phase_and_name_the_phase_gate_park():
    from ralphd.engine.loop import LoopSupervisor

    assert LoopSupervisor.PHASE_GATE_PARK_REASON == "phase_gate_operator_input_needed"
    abort = ("`ralphctl abort <run>` (`POST /abort`) from any park is the ordinary terminal write instead: "
             "`state: \"aborted\"`, `phase: null`, `pauseReason` and `inputQuestion` back to `null`, `approach` kept")
    for rel in ("SPEC.md", "docs/api.md"):
        row = " ".join(_pause_reason_row(rel).split())
        assert "no ruling releases any park" not in row, rel
        assert "In every case `approach` and `phase` are left untouched" not in row, rel
        assert "Either way the approach is **not** archived" not in row, rel
        assert abort in row, rel
        assert "`\"phase_gate_operator_input_needed\"` (v0.37 D.3) -- a plan phase's park" in row, rel
        assert "(`paused_resumed_phase_gate`) or `replan`, or ended by `ralphctl abort <run>`" in row, rel
    spec = " ".join(_pause_reason_row("SPEC.md").split())
    assert ("a `ralphctl rule` ruling releases no park, and the one ruling that releases a park by itself, an "
            "applied `amend <task> --reopen --file <ruling>` of a task the park names, releases only a "
            "`petition_hold` or dead-end park, never this one") in spec
    arch = _doc("docs/architecture.md")
    assert "a ruling never releases a park (no helper releases a park on a ruling any more)" not in arch
    assert ("the one ruling that releases a park by itself is an applied `amend --reopen` of a task a "
            "`petition_hold` or `dead_end` park names (`_release_park_for_reopened`, v0.42 B.3), never a findings "
            "or commit-secret park") in arch
    cli = _doc("docs/cli.md")
    assert ("The one ruling that releases a park by itself is `ralphctl amend <run-id> <task-id> --reopen --file "
            "<ruling>` of a `failed` or `petitioned` task that a `petition_hold` or `dead_end` park names "
            "(v0.42 B.3)") in cli


# Task 027 (the whole-set documentation pass, enumerated by term): the operator control table of SPEC 10.4
# carries `amend --reopen`, the bare `answer` and the abort exits; docs/api.md names the identity record the
# resolver's `dead_end.resolved` event carries beside a covering amendment (the record the engine builds in
# `resolver.amendment_backing`) and the exits the petition-held notice names; the architecture note says a
# waiver is never a ruling on a petition.

def test_operator_control_table_names_reopen_bare_answer_and_the_abort_exits():
    spec = _doc("SPEC.md")
    assert ("| `amend <id> <task> --reopen --file <f>` | reopen a `failed` or `petitioned` task: the file is its "
            "replacement criteria, attempts reset, back to `pending`; a `dead_end` or `petition_hold` park that "
            "names the task is released by the reopen with no separate `answer` (v0.42 B.3) |") in spec
    assert ("| `answer <id> [--note-file <f>]` | release a `petition_hold`, `dead_end` or `verified_unchanged` park "
            "once the plan or the state was changed") in spec
    assert ("| `abort <id>` | terminate the job, state `aborted`; one abort also ends an `awaiting_input` park or a "
            "`paused` hold with no answer and no further dispatch, and `resume` stays available (v0.42 B.4) |"
            ) in spec


def test_api_resolved_event_row_names_the_amendment_identity_the_engine_records():
    from ralphd.engine import resolver

    backed, errors = resolver.amendment_backing(
        {"operations": [{"op": "task-insert", "task": {
            "id": "t2", "supersedes": ["t1"], "successCriteria": "ruled text"}}]},
        {"t1": {"text": "ruled text", "file": "001-t1.md", "mode": "replace", "ts": "2026-01-01T00:00:00Z"}},
        {"tasks": [{"id": "t1"}]})
    assert errors == [] and len(backed) == 1
    identity = "`{" + ", ".join(backed[0]) + "}`"
    row = next(line for line in (REPO_ROOT / "docs/api.md").read_text(encoding="utf-8").splitlines()
               if line.startswith("| `dead_end.resolved` |"))
    assert "`amendments` (one " + identity in " ".join(row.split())
    assert "`amendments`" in _doc("SPEC.md")


def test_petition_notice_exits_and_the_waiver_is_not_a_ruling_in_the_api_and_architecture_docs():
    api = _doc("docs/api.md")
    assert ("`ralphctl amend <run> --waive <task>`, `amend <run> <task> --status validated|skipped` or `amend <run> "
            "<task> --reopen --file <ruling>`, then a bare `ralphctl answer <run>`") in api
    assert ("`ralphctl amend <run> --waive <task>`, `amend <run> <task> --status validated|skipped` or `amend <run> "
            "<task> --reopen --file <ruling>`, then a bare `ralphctl answer <run>`") in _doc("SPEC.md")
    arch = _doc("docs/architecture.md")
    assert ("A waiver covers findings, never a petition: a rejection whose blocking findings are all waived is not "
            "taken as verified while a petition is unruled (the rejection ladder withholds the stored waivers, "
            "`rejection.waiver_withheld`), and an `answer` that waives every blocking finding of a final review is "
            "refused with the park held") in arch
    assert "A host edit of the `tasks.json` view is reported (`plan.external_edit_refused`)" in arch


# Task 027 (retry): a resolver `escalate` parks the run on the dead-end park whatever the kind
# (`LoopSupervisor.RESOLVER_DISPATCH_KINDS` is every kind but `unreachable`, which always parks, and `_escalate_dead_end` parks on reason
# `resolver`), so `inputQuestion.deadEndKind` is not limited to the two kinds `pause` parks; and the
# outstanding-cure blocker is `state.is_review_cure` (a replacement of a current-pass cure counts, PRD
# v0.42 A.2), not a review-cure origin alone.

def test_dead_end_kind_docs_cover_every_kind_a_resolver_escalation_parks():
    from ralphd.engine import dead_end
    from ralphd.engine.loop import LoopSupervisor

    assert set(LoopSupervisor.RESOLVER_DISPATCH_KINDS) == (
        set(dead_end.DEAD_END_KINDS) - {dead_end.KIND_UNREACHABLE})
    api = _doc("docs/api.md")
    assert "`inputQuestion.deadEndKind` is `unreachable` or `validation_exhausted`," not in api
    assert ("and any of the three kinds but `unreachable` (`stagnation` and `no_selectable` included) when the resolver's "
            "`escalate` reply parks it") in api
    assert ("on `resolve` for any of the three kinds but `unreachable` (`stagnation` and `no_selectable` included) when the "
            "resolver's `escalate` reply asks you") in _doc("docs/cli.md")
    assert "a resolver `escalate` reply parks the run on the dead-end park below whatever the kind" in _doc("SPEC.md")
    assert ("an `escalate` reply parks the run on the dead-end park whatever the kind "
            "(`inputQuestion.deadEndKind` names it, `stagnation` and `no_selectable` included)") in _doc("docs/solution-tech-spec.md")


def test_outstanding_cure_blocker_docs_count_a_replacement_of_a_current_pass_cure():
    from ralphd.engine import state

    tasks = [{"id": "c1", "origin": "review-cure", "status": "skipped"},
             {"id": "r1", "origin": "resolver", "status": "pending", "supersedes": ["c1"]}]
    assert [t["id"] for t in state.review_cure_origin_outstanding(
        tasks, current_pass_ids=frozenset({"c1"}))] == ["r1"]
    spec = _doc("SPEC.md")
    assert "steering-origin task, or a non-terminal review-cure-origin task. The last two" not in spec
    assert ("a non-terminal cure task (`state.is_review_cure`: a review-cure-origin task, or, whatever its own "
            "origin, a replacement whose `supersedes` chain reaches a review-cure task of the current cure pass, "
            "PRD v0.42 A.2)") in spec
    assert "so a task of any origin whose `supersedes` chain reaches a review-cure task of the current cure pass counts too" in spec
    tech = _doc("docs/solution-tech-spec.md")
    assert ("whatever its own origin, a replacement whose `supersedes` chain reaches a review-cure task of the "
            "current cure pass (`state.is_review_cure`, PRD v0.42 A.2)") in tech
    assert "or while a cure task is unfinished" in tech
    assert ("so a task of any origin whose `supersedes` chain reaches a review-cure task of the current cure "
            "pass is outstanding too") in _doc("docs/architecture.md")


# Task 027 (retry 2): the no-progress guard is a dead end like the others. Under `dead_end: resolve` the
# resolver sees it first and its `escalate` reply parks the run (`_handle_dead_end` returns "parked" for
# any kind), `pause` does not park it (`dead_end.PAUSE_PARKED_KINDS`), and a plan finished but for
# unsettled petitions goes to final review on its first no-progress pass (`_leftover_petitions`, PRD v0.42
# B.1), so no routing passage may say the guard never parks or always archives and replans.

def test_no_progress_routing_docs_name_the_resolver_park_and_the_leftover_petition_review():
    from ralphd.engine import dead_end, transitions
    from ralphd.engine.loop import LoopSupervisor

    assert dead_end.KIND_STAGNATION not in dead_end.PAUSE_PARKED_KINDS
    assert callable(LoopSupervisor._leftover_petitions)
    spec = _doc("SPEC.md")
    assert "A stagnating approach or a broken task graph never parks the run" not in spec
    assert ("The run parks only when the resolver's `escalate` reply asks the operator -- the dead-end park "
            "(`inputQuestion.kind: \"dead_end\"`, `deadEndKind` naming the kind, `no_selectable` and "
            "`stagnation` included)") in spec
    assert "| **No progress on a plan finished but for unsettled petitions** (v0.42 B.1)" in spec
    assert "A resolver `escalate` reply parks instead (above), with nothing archived" in spec
    tech = _doc("docs/solution-tech-spec.md")
    assert '"no progress on any approach: archive, approach + 1; none left: exhausted"' not in tech
    assert ('DeadEnd -->|"an unreachable plan, or the resolver escalates (any other kind), or pause is '
            'set (validation_exhausted)"| DeadPark') in tech
    assert ("the no-progress guard on a plan finished but for unsettled petitions routes here on its first pass "
            "(v0.42 B.1)\"| Review") in tech
    cli = _doc("docs/cli.md")
    assert "The no-progress guard never stops a run for an operator" not in cli
    assert "The no-progress guard stops a run for you only when the resolver's `escalate` reply parks it" in cli
    note = transitions.guard_condition_note("stagnation_exhausted")
    assert "neither repaired the plan nor escalated it to the dead-end park" in note
    assert " ".join(note.split()) in _doc("docs/architecture.md")


# The operator skill's section on how a session operates runs (PRD v0.45 G.4).

def test_the_operator_skill_says_how_a_session_operates_its_runs():
    raw = (REPO_ROOT / "skills/ralphd/SKILL.md").read_text(encoding="utf-8")
    sections = dict(part.split("\n", 1) for part in raw.split("\n## ")[1:])
    headings = list(sections)
    assert "Ways of operating" in headings
    assert headings.index("Ways of operating") == headings.index("Being called back") + 1
    assert "\nralphctl on-event <run> " in sections["Watching a run"]
    called_back = " ".join(sections["Being called back"].split())
    assert called_back.startswith("The session which owns a run subscribes to it and does not poll.")
    ways = " ".join(sections["Ways of operating"].split())
    for passage in (
            "The aim: a session spends tokens only when a run needs a decision or an action.",
            "**Development goes through a run.**",
            "**One babysitting session per run**, subscribed with `--on-event` at launch.",
            "**Wake for a need, not by the clock.**",
            "**Report upwards only what the reader must act on or decide**",
            "### The babysitting session",
            "**Subscribe at launch** with `start --on-event`",
            "**Let a script, not the session, watch for what no event tells.**",
            "**Wrap up when the run ends:**",
            "An `input_needed` with the reason `declared`, `operator_files` or `long_wait` is not "
            "a parked run: a deferred task waits, and `answer` does not settle it."):
        assert passage in ways, passage
