"""D.6, B.1, D.1: command records with a principal, their readers of a1's, and the socket's line of version 2."""

from __future__ import annotations

import pytest

from ralphd.dist import admin
from ralphd.dist.protocol import codec, command_records, engine_records, equality, frames, line
from ralphd.dist.protocol.durable import UnreadableRecord, write_record

pytestmark = pytest.mark.unit

WHO = {"id": "local", "name": "local"}
A1_BINDING = {"run": "run-1", "epoch": 1, "assignment": "a-1", "kind": "note", "arguments": "{}"}
BINDING = {**A1_BINDING, "principal": WHO}


def test_the_records_are_a1s_with_a_principal():
    assert set(command_records.BINDING_FIELDS) == set(equality.BINDING_FIELDS)
    assert set(frames.SPECS["command"].fields) == {"command", *equality.BINDING_FIELDS, "generation"}
    assert "principal" in equality.BINDING_FIELDS
    assert frames.SPECS["lookup"].fields == frames.SPECS["command"].fields
    assert set(command_records.INBOX_FIELDS) == {*engine_records.COMMAND_FIELDS, "principal"}


@pytest.mark.parametrize("principal", [WHO, None])
def test_a_binding_keeps_its_principal(principal):
    binding = {**A1_BINDING, "principal": principal}
    assert command_records.encode_binding(binding) == binding
    assert command_records.decode_binding(codec.decode(codec.canonical_dumps(binding))) == binding
    assert command_records.read_binding(binding) == binding


def test_an_a1_binding_reads_as_of_nobody_and_is_no_version_2_binding():
    assert command_records.read_binding(A1_BINDING) == {**A1_BINDING, "principal": None}
    with pytest.raises(codec.CodecError):
        command_records.decode_binding(A1_BINDING)
    with pytest.raises(codec.CodecError):
        command_records.encode_binding(A1_BINDING)


@pytest.mark.parametrize("principal", ["local", {"id": "x"}, {"id": "x", "name": "n", "role": "admin"}, {"id": 1, "name": "n"}])
def test_a_principal_is_an_id_and_a_name(principal):
    for read in (command_records.decode_binding, command_records.read_binding):
        with pytest.raises(codec.CodecError):
            read({**A1_BINDING, "principal": principal})


@pytest.mark.parametrize("frame_type", ["command", "lookup"])
def test_a_frame_carries_the_principal(frame_type):
    fields = {"link": 1, "attempt": 2, "number": 3, "command": "c-1", **BINDING, "generation": 3}
    data = frames.encode_frame(frame_type, **fields)
    assert frames.decode_frame(data).fields["principal"] == WHO
    without = {name: value for name, value in codec.decode(data).items() if name != "principal"}
    with pytest.raises(codec.CodecError):
        frames.decode_frame(codec.canonical_dumps(without))


def test_refusal_evidence_of_either_version_is_read():
    body = {"command": "c-1", "logged": A1_BINDING, "received": BINDING}
    read = command_records.read_refusal(body)
    assert (read["logged"]["principal"], read["received"]["principal"]) == (None, WHO)
    assert command_records.decode_refusal(read) == read
    with pytest.raises(codec.CodecError):
        command_records.decode_refusal(body)


def test_the_principal_is_part_of_binding_equality():
    assert equality.same_binding(BINDING, dict(BINDING))
    assert not equality.same_binding(BINDING, {**BINDING, "principal": None})
    assert not equality.same_binding(BINDING, {**BINDING, "principal": {**WHO, "id": "b"}})


def _inbox(run_dir):
    return run_dir / "inbox" / "1" / engine_records.command_name("c-1")


@pytest.mark.parametrize("principal", [WHO, None])
def test_an_inbox_entry_holds_the_principal(tmp_path, principal):
    command_records.send_command(tmp_path, inbox=1, command="c-1", assignment="a-1", epoch=1, kind="steer",
                                 arguments="{}", principal=principal)
    entry = command_records.read_inbox(_inbox(tmp_path))
    assert (entry["principal"], entry["legacy"]) == (principal, False)


def test_an_a1_inbox_entry_is_read_as_legacy_without_an_author(tmp_path):
    engine_records.send_command(tmp_path, inbox=1, command="c-1", assignment="a-1", epoch=1, kind="note")
    assert command_records.read_inbox(_inbox(tmp_path)) == {
        "command": "c-1", "assignment": "a-1", "epoch": 1, "kind": "note", "arguments": "{}",
        "principal": None, "legacy": True,
    }
    assert command_records.read_inbox(tmp_path / "none") is None
    write_record(_inbox(tmp_path), {"command": "c-1"})
    with pytest.raises(UnreadableRecord):
        command_records.read_inbox(_inbox(tmp_path))


# ---- the socket's line -----------------------------------------------------------------------------


def test_the_verbs_are_a1s_their_arguments_without_the_id():
    assert tuple(line.VERB_ARGS) == admin.ADMIN_VERBS
    assert not any("id" in {*required, *optional} for required, optional in line.VERB_ARGS.values())
    assert set(line.WRITE_VERBS) == {"register", "submit", "resume", "command", "abort", "backup"}


def test_a_line_is_read_back():
    args = {"run": "run-1", "kind": "note", "arguments": {"n": 1}}
    data = line.encode_line("command", args, token="t", request_id="r-1")
    found = line.decode_envelope(data)
    assert found == line.Line("t", "r-1", "command", args)
    assert line.decode_args(found, command_records.A1_KINDS) == args
    assert line.decode_envelope(line.encode_line("nodes", {})) == line.Line(None, None, "nodes", {})


@pytest.mark.parametrize("data", [
    b'{"verb":"nodes"}',
    b'{"verb":"submit","run":"run-1","payload":{}}',  # a flat a1 line
    b'{"verb":"nodes","args":{},"extra":1}',
    b'{"verb":"nodes","args":[]}',
    b'{"verb":1,"args":{}}',
    b'{"verb":"nodes","args":{},"token":null}',
    b'{"verb":"nodes","args":{},"id":1}',
    b'{"verb":"nodes","args":{},"token":"a","token":"b"}',
    b'[]',
    b'not json',
])
def test_a_line_of_another_shape_is_a_bad_request(data):
    with pytest.raises(line.LineRefused) as refused:
        line.decode_envelope(data)
    assert refused.value.reason == "bad_request"


@pytest.mark.parametrize(("data", "found"), [
    (b'{"verb":"submit","id":"r-1","args":[]}', ("r-1", "submit", {})),
    (b'{"verb":"submit","id":"r-1","args":{"run":"run-1","payload":{"n":1.5}}}', ("r-1", "submit", {"run": "run-1"})),
    (b'{"verb":"submit","run":"run-1","payload":{}}', (None, "submit", {})),  # a flat a1 line
    (b' { "verb" : "command", "id" : 1, "args" : {"run":"r","kind":"note","kind":"note"} } ', (None, "command", {"run": "r"})),
    (b'{"verb":"submit","id":"a","id":"b","args":{}}', (None, "submit", {})),
    (b'{"verb":"submit","verb":"submit","id":"r-1","args":{}}', ("r-1", "submit", {})),
    (b'{"verb":"nodes","verb":"submit","id":"r-1","args":{}}', ("r-1", "", {})),  # which one is not known
    (b'{"verb":"submit","id":"\xff","args":{"run":"\\ud800"}}', (None, "submit", {})),
    (b'{"verb":"submit","id":"r-1","args":{"run":"ru', ("r-1", "submit", {})),
    (b'{"verb":"submit","id":"r-1","args":{}} more', ("r-1", "submit", {})),
    (b'{"verb":"submit","id":"r-1","args":' + b"[" * 100_000, ("r-1", "submit", {})),
])
def test_a_refused_line_says_which_write_it_asks(data, found):
    with pytest.raises(line.LineRefused):
        line.decode_envelope(data)
    assert line.refused_write(data) == line.Line(None, *found)


@pytest.mark.parametrize(("args", "found"), [
    (b'{"arguments":{"b" : 1, "a":"\\u00e9"}}', '{"a":"\u00e9","b":1}'.encode()),
    (b'{"arguments":[1, 2] , "run":"r"}', b"[1,2]"),
    (b'{"arguments": {"a" : 1.5} }', b'{"a" : 1.5}'),  # what the codec does not take, as it was given
    (b'{"arguments":{"a":1, "a":2}}', b'{"a":1, "a":2}'),
    (b'{"arguments":"\xff"}', b'"\xff"'),
    (b'{"arguments":{},"arguments":{}}', b""),
    (b'{"run":"r"}', b""),
    (b"[]", b""),
    (b'{"arguments":{}},"args":{"arguments":{}}', b""),
])
def test_a_refused_line_gives_the_bytes_of_its_commands_arguments(args, found):
    data = b'{"verb":"command","more":1,"args":' + args + b"}"
    with pytest.raises(line.LineRefused):
        line.decode_envelope(data)
    assert line.refused_arguments(data) == found


def test_a_refused_text_with_half_a_pair_gives_its_arguments_bytes():
    assert line.refused_arguments('{"args":{"arguments":"\ud800"}}') == b'"\xed\xa0\x80"'


@pytest.mark.parametrize("data", [
    b"", b"not json", b'["verb","submit"]', b'{"args":{"verb":"submit"}}', b'{"verb":"nodes","args":[]}',
    b'{"verb":["submit"],"args":{}}', b'{"verb":"submi', b'{"verb":"none","args":[]}',
    b'{"verb":"submit","token":"t","args":[]}', b'{"verb":"submit","args":{},"token":null}',
    b'{"verb":"submit","token":"cut sh',
])
def test_a_refused_line_that_names_no_write_or_holds_a_token_asks_none(data):
    with pytest.raises(line.LineRefused):
        line.decode_envelope(data)
    assert line.refused_write(data) is None


def _refusal(verb, args, request_id="r-1", offered=command_records.A1_KINDS):
    with pytest.raises(line.LineRefused) as refused:
        line.decode_args(line.Line(None, request_id, verb, args), offered)
    return refused.value.reason


def test_the_envelope_is_read_before_the_verb_is_looked_up():
    assert line.decode_envelope(b'{"verb":"nope","args":{}}').verb == "nope"
    assert _refusal("nope", {}) == "unknown_verb"


@pytest.mark.parametrize("verb, args", [
    ("command", {"run": "r", "kind": "note", "arguments": {}, "id": "c"}),
    ("submit", {"run": "r"}),
    ("nodes", {"run": "r"}),
    ("abort", {"run": 1}),
])
def test_arguments_that_do_not_fit_the_verb_are_a_bad_request(verb, args):
    assert _refusal(verb, args) == "bad_request"


@pytest.mark.parametrize("verb", line.WRITE_VERBS)
def test_a_write_needs_a_request_id(verb):
    required = {name: "x" for name in line.VERB_ARGS[verb][0]}
    assert _refusal(verb, required, request_id=None) == "request_id_required"
    assert _refusal(verb, required, request_id="") == "bad_request"


@pytest.mark.parametrize("kind, reason", [
    ("", "bad_request"),
    ("abort", "bad_request"),
    ("steer", "unknown_command_kind"),
    ("delete", "unknown_command_kind"),
])
def test_a_kind_is_judged_against_the_closed_list(kind, reason):
    assert _refusal("command", {"run": "r", "kind": kind, "arguments": {}}) == reason


def test_the_closed_list_is_the_seven_kinds():
    assert command_records.COMMAND_KINDS == ("note", "release", "steer", "budget", "answer", "rule", "amend")
    for kind in command_records.COMMAND_KINDS:
        line.check_kind(kind, command_records.COMMAND_KINDS)
    with pytest.raises(line.LineRefused):
        line.check_kind("abort", (*command_records.COMMAND_KINDS, "abort"))
