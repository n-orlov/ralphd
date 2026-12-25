"""PRD v0.33 B.1: no spelling of a credential survives in what the codex runner and wrapper keep.

Split out of test_codex_runner.py (same nodes, same bodies) so that no one module takes a large part
of a gate shard. The setup, the fake secrets and the profile helpers are imported from there.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from ralphd.cli import log_render
from ralphd.harness import codex as codex_mod
from tests.component.engine.test_codex_runner import (
    FAKE_BASE_URL,
    FAKE_TOKEN,
    MODEL_REF,
    _all_files,
    _header_values,
    _run,
    _setup,
    _write,
)

_ESCAPED_SECRETS = {
    "plain": "fake-ONLY-escape-credential-alpha-0123456789",
    "quoted": 'fake-ONLY-escape-credential-"alpha"-0123456789',
    "backslash": r"fake-ONLY-escape-credential-alpha\beta-0123456789",
    "both": 'fake-ONLY-escape-"a\\b"-credential-0123456789',
    "unicode": "fake-ONLY-escape-credential-ünï-0123456789",
    "control": "fake-ONLY-escape-credential-tab\there-0123456789",
}


@pytest.mark.parametrize("in_map", [True, False], ids=["in-live-map", "header-only"])
@pytest.mark.parametrize("shape", sorted(_ESCAPED_SECRETS))
def test_a_credential_with_json_special_characters_is_masked_in_every_decoded_stream(
        tmp_path, monkeypatch, shape, in_map):
    """A quote, a backslash, a control or a non-ASCII character is written
    escaped in serialized JSON, so the value must be masked there in its
    escaped spelling too: after DECODING each retained stream, the credential
    is gone, with or without the engine's live redaction map knowing it."""
    from ralphd.engine import redact
    secret = _ESCAPED_SECRETS[shape]
    _setup(monkeypatch, tmp_path, headers={"X-Api-Key": secret, "X-Org-Id": "acme-corp"},
           STUB_CODEX_SCENARIO="echo_stderr",
           STUB_CODEX_STDERR_LINES=f"saw {secret}",
           STUB_CODEX_TEXT=f"The credential is {secret}\n<promise>COMPLETE</promise>")
    monkeypatch.setattr(redact, "_map", {secret: "peer:credential"} if in_map else {})
    result, obs, itdir = _run(tmp_path)
    assert not result.error_message
    assert _header_values(obs)["X-Api-Key"] == secret  # delivery is preserved

    def holds(value) -> bool:
        if isinstance(value, str):
            return secret in value
        if isinstance(value, dict):
            return any(holds(v) for v in value.values())
        if isinstance(value, list):
            return any(holds(v) for v in value)
        return False

    for name in ("output.jsonl", "output.codex.jsonl"):
        lines = (itdir / name).read_text().splitlines()
        assert lines
        assert not any(holds(json.loads(line)) for line in lines), name
    log_text = log_render.render_to_text((itdir / "output.jsonl").read_text(), False,
                                         log_render.new_render_state())
    assert secret not in log_text
    assert secret not in result.final_text
    assert "[REDACTED:" in result.final_text
    for f in _all_files(itdir):
        assert secret not in f.read_text(errors="replace"), f


@pytest.mark.parametrize("value", [
    'a"b-secret-value-123', r"a\b-secret-value-123", "tab\there-secret-123",
    "ünï-secret-value-123", 'mix"\\-secret-value-123'])
def test_scrub_text_masks_a_secret_in_every_json_spelling(value):
    from ralphd.engine import redact
    extra = {value: "lbl"}
    for ascii_only in (False, True):
        once = json.dumps({"k": value}, ensure_ascii=ascii_only)
        twice = json.dumps({"k": once}, ensure_ascii=ascii_only)
        for doc in (once, twice):
            out = redact.scrub_text(doc, extra)
            assert "[REDACTED:lbl]" in out
            assert json.loads(out)  # still valid JSON
            assert value not in json.dumps(json.loads(out), ensure_ascii=False)
    assert redact.scrub_text(f"raw {value} text", extra) == "raw [REDACTED:lbl] text"


def test_the_wrapper_mask_covers_json_spellings_of_the_token_and_headers(monkeypatch):
    token = 'tok-"quoted"-\\-0123456789'
    header = 'hdr-"x"-\\-0123456789'
    monkeypatch.setattr(codex_mod, "_extra_masks", {header: "[REDACTED:codex-header:H]"})
    doc = json.dumps({"a": token, "b": header})
    out = codex_mod.mask_all(doc, token)
    assert token not in out and header not in out
    assert json.loads(out) == {"a": "[REDACTED:env:AWS_BEARER_TOKEN_BEDROCK]",
                               "b": "[REDACTED:codex-header:H]"}


_JSON_LITERAL = re.compile(r'"(?:[^"\\\n]|\\.)*"')


def _recoverable(value, secret: str) -> bool:
    """Can `secret` be read back out of `value` by JSON decoding, however
    deep? A string holds it verbatim, or decodes (whole, or any JSON string
    literal inside it) to something that does."""
    if isinstance(value, dict):
        return any(_recoverable(v, secret) for v in value.values())
    if isinstance(value, list):
        return any(_recoverable(v, secret) for v in value)
    if not isinstance(value, str):
        return False
    if secret in value:
        return True
    try:
        whole = json.loads(value)
    except (ValueError, TypeError):
        whole = None
    if whole is not None and whole != value and _recoverable(whole, secret):
        return True
    for m in _JSON_LITERAL.finditer(value):
        if "\\" in m.group(0):
            try:
                inner = json.loads(m.group(0))
            except ValueError:
                continue
            if inner != value and _recoverable(inner, secret):
                return True
    # A bare string body (no quotes round it, in prose or in a body), read
    # back by a tolerant decoder of its own: every escape decoded, surrogate
    # pairs joined, whatever is around it.
    for segment in re.split(r'["\n]', value):
        if "\\" in segment:
            inner = _decode_escapes(segment)
            if inner != segment and _recoverable(inner, secret):
                return True
    return False


_SIMPLE_ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


def _decode_escapes(segment: str) -> str:
    def one(m):
        esc = m.group(1)
        if esc[0] == "u" and len(esc) == 5:
            return chr(int(esc[1:], 16))
        return _SIMPLE_ESCAPES.get(esc, esc)
    text = re.sub(r"\\(u[0-9a-fA-F]{4}|.)", one, segment)
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _nest(secret: str, depth: int, *, ascii_only: bool = False) -> str:
    payload = secret
    for _ in range(depth):
        payload = json.dumps({"payload": payload}, ensure_ascii=ascii_only)
    return payload


def _u_escaped(text: str) -> str:
    """`text` as a JSON string body with EVERY character written `\\uXXXX` in
    upper-case hex -- an escape `json.dumps` never writes."""
    return "".join(f"\\u{ord(c):04X}" for c in text)


_NESTED_SECRETS = {
    "plain": "fake-ONLY-nested-apikey-alpha-0123456789",
    "quoted": 'fake-ONLY-nested-apikey-"alpha"-0123456789',
    "backslash": "fake-ONLY-nested-apikey-alpha\\beta-0123456789",
}


def _referenced_apikey_run(tmp_path, monkeypatch, secret: str, in_map: bool, *,
                           text: str, stderr_line: str):
    """A codex profile whose X-Api-Key is a `${file:}` reference, resolved by
    `resolve_profile`, run through `CodexRunner` against the shipped stub,
    which echoes `text` as the agent message and `stderr_line` on stderr."""
    import yaml
    from ralphd.cli import llm_profiles
    from ralphd.engine import redact
    cred = _write(tmp_path / "creds" / "apikey", secret + "\n")
    doc = {"harness": "codex", "model": MODEL_REF,
           "env": {"AWS_BEARER_TOKEN_BEDROCK": FAKE_TOKEN, "AIGW_OPENAI_BASE_URL": FAKE_BASE_URL},
           "pi": {"providers": {"aigw-openai": {
               "baseUrl": FAKE_BASE_URL, "api": "openai-responses",
               "headers": {"X-Api-Key": f"${{file:{cred}}}"}}}}}
    reg = tmp_path / "registry"
    _write(reg / "llm-profiles" / "gw-codex.yaml", yaml.safe_dump(doc))
    ref_names: set[str] = set()
    prof = llm_profiles.resolve_profile("gw-codex", reg, dict(os.environ),
                                        header_ref_names=ref_names)
    assert ref_names == {"X-Api-Key"}
    assert prof["pi"]["providers"]["aigw-openai"]["headers"]["X-Api-Key"] == secret
    assert "|" not in stderr_line  # the stub's line separator
    _setup(monkeypatch, tmp_path, STUB_CODEX_SCENARIO="echo_stderr",
           STUB_CODEX_TEXT=text, STUB_CODEX_STDERR_LINES=stderr_line)
    for k, v in prof["env"].items():
        monkeypatch.setenv(k, v)
    (tmp_path / "home" / ".pi" / "agent" / "models.json").write_text(json.dumps(prof["pi"]))
    monkeypatch.setattr(redact, "_map", {secret: "test:referenced-apikey"} if in_map else {})
    result, obs, itdir = _run(tmp_path)
    assert result.exit_code == 0 and not result.error_message
    assert _header_values(obs)["X-Api-Key"] == secret  # delivery is preserved
    assert secret not in obs["config_toml"]
    assert not any(secret in arg for arg in obs["argv"])
    return result, itdir


def _leaks(result, itdir: Path, secret: str) -> dict[str, bool]:
    leaks = {}
    for name in ("output.jsonl", "output.codex.jsonl"):
        lines = (itdir / name).read_text().splitlines()
        assert lines
        leaks[name] = _recoverable([json.loads(line) for line in lines], secret)
    rendered = log_render.render_to_text((itdir / "output.jsonl").read_text(), False,
                                         log_render.new_render_state())
    leaks["log_render"] = _recoverable(rendered.splitlines(), secret)
    leaks["final_text"] = _recoverable(result.final_text, secret)
    stderr = (itdir / "output.codex-scratch" / "stderr.log").read_text()
    leaks["stderr.log"] = _recoverable(stderr.splitlines(), secret)
    return leaks


@pytest.mark.parametrize("in_map", [True, False], ids=["in-live-map", "header-only"])
@pytest.mark.parametrize("depth", [0, 1, 2, 3, 4, 5])
@pytest.mark.parametrize("shape", sorted(_NESTED_SECRETS))
def test_a_referenced_credential_is_not_recoverable_from_any_json_nesting_depth(
        tmp_path, monkeypatch, shape, depth, in_map):
    """However many JSON documents deep the agent nests a referenced
    credential (a quote and a backslash double their escapes at every level),
    decoding the retained streams never gives it back; the plain value is the
    control."""
    secret = _NESTED_SECRETS[shape]
    payload = _nest(secret, depth)
    result, itdir = _referenced_apikey_run(tmp_path, monkeypatch, secret, in_map,
                                           text=payload, stderr_line=payload)
    leaks = _leaks(result, itdir, secret)
    assert not any(leaks.values()), leaks
    assert "[REDACTED:" in result.final_text


@pytest.mark.parametrize("in_map", [True, False], ids=["in-live-map", "header-only"])
def test_a_credential_written_with_escapes_json_dumps_never_writes_is_not_recoverable(
        tmp_path, monkeypatch, in_map):
    """Beyond the canonical spellings: every character as upper-case
    `\\uXXXX`, an escaped solidus, and a document nested as a string inside
    free text (not a whole-string JSON value) still decode to nothing."""
    secret = 'fake-ONLY-nonstandard-"key"/with\\slash-0123456789'
    inner = '{"k": "' + _u_escaped(secret) + '", "url": "a\\/b"}'
    text = "agent says " + json.dumps({"doc": inner}) + " and " + json.dumps(_nest(secret, 3))
    stderr_line = "codex: " + json.dumps(inner)
    result, itdir = _referenced_apikey_run(tmp_path, monkeypatch, secret, in_map,
                                           text=text, stderr_line=stderr_line)
    leaks = _leaks(result, itdir, secret)
    assert not any(leaks.values()), leaks


def _utf16_escaped(text: str) -> str:
    """`text` as a bare JSON string body, every UTF-16 code unit `\\uxxxx` in
    lower-case hex (a supplementary character becomes a surrogate pair)."""
    units = text.encode("utf-16-be")
    return "".join(f"\\u{int.from_bytes(units[i:i + 2], 'big'):04x}"
                   for i in range(0, len(units), 2))


_BARE_BODY_SECRETS = {
    "quote-backslash": 'fake-ONLY-string-body-7249-"alpha"\\beta',
    "astral-solidus": 'fake-ONLY-bare-body-"x"\\y/\U0001F9EA-\u00e9-0123',
}


@pytest.mark.parametrize("in_map", [True, False], ids=["in-live-map", "header-only"])
@pytest.mark.parametrize("shape", sorted(_BARE_BODY_SECRETS))
def test_a_credential_echoed_as_a_bare_escaped_string_body_is_not_recoverable(
        tmp_path, monkeypatch, shape, in_map):
    """The agent echoes the credential as a JSON string BODY with no quotes
    round it, every character `\\uxxxx`: ordinary JSON decoding of that body
    gives the value back, so every retained stream masks it."""
    secret = _BARE_BODY_SECRETS[shape]
    body = _utf16_escaped(secret)
    assert json.loads('"' + body + '"') == secret
    result, itdir = _referenced_apikey_run(tmp_path, monkeypatch, secret, in_map,
                                           text=body, stderr_line=body)
    leaks = _leaks(result, itdir, secret)
    assert not any(leaks.values()), leaks
    assert "[REDACTED:" in result.final_text


@pytest.mark.parametrize("in_map", [True, False], ids=["in-live-map", "header-only"])
def test_a_partly_escaped_bare_body_in_prose_is_not_recoverable(tmp_path, monkeypatch, in_map):
    """Same rule, other spellings: a credential with no JSON-special character
    at all, one letter written `\\u0066` amid prose; a quoted one written with
    `\\"` and `\\/` and raw letters; and a body escaped twice by hand (the
    body of a body), none in quotes. Text around each survives."""
    secret = "fake-ONLY-plain-apikey/7741-0123456789"
    quoted = 'fake-ONLY-quoted-"k"\\v-5518'
    once = "\\u0066ake-ONLY-plain-apikey\\/7741-0123456789"
    assert json.loads('"' + once + '"') == secret
    twice = json.dumps(_utf16_escaped(secret))[1:-1]
    text = f"key is {once} -- again {twice} -- end"
    stderr_line = "codex: header " + once + " sent"
    result, itdir = _referenced_apikey_run(tmp_path, monkeypatch, secret, in_map,
                                           text=text, stderr_line=stderr_line)
    leaks = _leaks(result, itdir, secret)
    assert not any(leaks.values()), leaks
    assert result.final_text.startswith("key is ") and result.final_text.endswith(" end")
    from ralphd.engine import redact
    hand = 'fake-ONLY-quoted-\\"k\\"\\\\v-5518'
    assert json.loads('"' + hand + '"') == quoted
    out = redact.mask_values("prose " + hand + " tail", {quoted: "[M]"})
    assert out == "prose [M] tail"


def test_a_map_only_secret_is_masked_in_final_text(tmp_path, monkeypatch):
    """A live-map secret that is no header value (the wrapper does not know
    it) is masked in `final_text` too, not only in the files: plain, quoted
    and as a bare escaped body."""
    from ralphd.engine import redact
    secret = 'fake-ONLY-map-only-"m"\\n-0123456789'
    text = f"plain {secret} body {_utf16_escaped(secret)} doc {_nest(secret, 2)}"
    _setup(monkeypatch, tmp_path, STUB_CODEX_SCENARIO="echo_stderr",
           STUB_CODEX_TEXT=text, STUB_CODEX_STDERR_LINES="no secret here")
    monkeypatch.setattr(redact, "_map", {secret: "env:MAP_ONLY_TOKEN"})
    result, _obs, itdir = _run(tmp_path)
    assert result.exit_code == 0 and not result.error_message
    leaks = _leaks(result, itdir, secret)
    assert not any(leaks.values()), leaks
    assert result.final_text.count("[REDACTED:env:MAP_ONLY_TOKEN]") == 3


def test_mask_values_leaves_unrelated_escapes_and_bad_escapes_alone():
    """Only a run that decodes to a value changes: other escapes, an invalid
    escape and a lone surrogate are left byte for byte, and a masked line
    holding them still parses."""
    from ralphd.engine import redact
    secret = 'fake-ONLY-"lone"-0123456789'
    other = json.dumps({"a": "\\ud800 \\q \\u00E9 \\/ x", "b": "\ud800"})
    assert redact.mask_values(other, {secret: "[M]"}) == other
    line = json.dumps({"a": "\ud800 " + _utf16_escaped(secret) + " \\q", "b": secret})
    out = redact.mask_values(line, {secret: "[M]"})
    assert json.loads(out) == {"a": "\ud800 [M] \\q", "b": "[M]"}


@pytest.mark.parametrize("ascii_only", [False, True])
def test_scrub_text_masks_a_redaction_map_secret_at_any_depth_and_keeps_the_line_valid(
        monkeypatch, ascii_only):
    """A live-map secret (not a header) with every JSON-special kind of
    character, nested eight deep with `ensure_ascii` alternating per level, is
    masked, and the scrubbed line still parses; a line with no secret is left
    byte for byte as it was."""
    from ralphd.engine import redact
    secret = 'fake-ONLY-map-"q"\\b\tü-0123456789'
    monkeypatch.setattr(redact, "_map", {secret: "env:SOME_TOKEN"})
    payload = secret
    for level in range(8):
        payload = json.dumps({"payload": payload}, ensure_ascii=(level % 2 == 0) == ascii_only)
    line = json.dumps({"type": "message_end", "text": payload})
    out = redact.scrub_text(line)
    assert not _recoverable(json.loads(out), secret)
    assert "[REDACTED:env:SOME_TOKEN]" in out
    untouched = json.dumps({"k": "no secret \\/ here \u00e9 \"q\" " + _nest("other", 4)})
    assert redact.scrub_text(untouched) == untouched


def test_the_wrapper_mask_reaches_any_depth_for_the_token_and_headers(monkeypatch):
    token = 'tok-"deep"-\\-0123456789'
    header = 'hdr-"deep"-\\-0123456789'
    monkeypatch.setattr(codex_mod, "_extra_masks", {header: "[REDACTED:codex-header:H]"})
    doc = json.dumps({"a": _nest(token, 6), "b": _nest(header, 6)})
    out = codex_mod.mask_all(doc, token)
    parsed = json.loads(out)
    assert not _recoverable(parsed, token) and not _recoverable(parsed, header)
    assert "REDACTED:env:AWS_BEARER_TOKEN_BEDROCK" in out and "REDACTED:codex-header:H" in out


def test_header_env_splits_names_from_values():
    names, values = codex_mod.header_env({"A": "one", "B": "two"})
    assert set(names) == {"A", "B"}
    assert {values[v] for v in names.values()} == {"one", "two"}
    assert all(not any(val in n for val in values.values()) for n in names.values())


def test_the_wrapper_scrub_keeps_the_header_variables():
    names, values = codex_mod.header_env({"A": "one"})
    env = dict(values, PATH="/bin", CODEX_FOO="x")
    codex_mod.scrub_environ(env)
    assert all(v in env for v in values)
    assert "CODEX_FOO" not in env
