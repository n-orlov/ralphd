"""P.3, P.11, C.6, Decisions 5 and 7: frame types, link ids and numbers, versioning, retired types."""

from __future__ import annotations

import pytest

from ralphd.dist.protocol import codec, frames
from ralphd.dist.protocol.codec import CodecError
from ralphd.dist.protocol.frames import FrameRefusal

# the frame types P names, and which of them change durable state at the receiver (are numbered)
EXPECTED_TYPES = {
    "connect": False,
    "join": False,
    "challenge": False,
    "proof": False,
    "proceed": False,
    "enrol": False,
    "enrolled": False,
    "hello": False,
    "welcome": False,
    "assignment": True,
    "resend": True,
    "command": True,
    "lookup": True,
    "accepted": True,
    "live": True,
    "events": True,
    "finished": True,
    "result": True,
    "evidence": True,
    "evidence_ack": True,
    "link_ack": False,
    "event_ack": False,
    "nack": False,
    "position_query": False,
    "heartbeat": False,
    "open": False,
    "grant": False,
    "cancel": False,
    "head": False,
    "mark": False,
    "end": False,
    "error": False,
}

RUN = {"run": "run-1", "epoch": 1, "assignment": "asg-1"}
TUPLE = {"assignment": "asg-1", "epoch": 1, "outcome": "succeeded", "evidence": "child", "final": 3}
LAUNCHER = {"state": "exited", "outcome": "succeeded", "evidence": "child", "mark": None}
ASSIGNMENT = {
    "run": "run-1",
    "assignment": "asg-1",
    "job": "job-1",
    "epoch": 1,
    "node": "node-a",
    "installation": "inst-a",
    "catalogue": "cat-1",
    "generation": 4,
    "payload": "{}",
    "sha256": "0" * 64,
    "stop_timeout_seconds": 30,
}
COMMAND = {
    "command": "c-1",
    "run": "run-1",
    "epoch": 1,
    "assignment": "asg-1",
    "kind": "note",
    "arguments": '{"text":"hi"}',
    "principal": {"id": "local", "name": "local"},
    "generation": 5,
}
HELLO = {
    "type": "hello",
    "version": 3,
    "attempt": 1,
    "name": "node-a",
    "identity": "inst-a",
    "catalogue": "cat-1",
    "generation": 4,
    "scan": "ok",
    "watermarks": [{"run": "run-1", "epoch": 1, "position": 2}],
    "evidence": [],
    "entries": [],
    "digest": "0" * 64,
}

OPENING = {"version": 3, "name": "node-a", "identity": "inst-a", "key": "a" * 64}

BODIES = {
    "connect": OPENING,
    "join": {**OPENING, "key": None},
    "challenge": {"catalogue": "cat-1", "random": "b" * 64},
    "proof": {"signature": "c" * 128},
    "proceed": {"catalogue": "cat-1"},
    "enrol": {"public_key": "d" * 64, "signature": "c" * 128, "token": "rdc_n_x"},
    "enrolled": {},
    "hello": HELLO,
    "welcome": {"version": 3, "catalogue": "cat-1", "generation": 4, "positions": []},
    "assignment": ASSIGNMENT,
    "resend": ASSIGNMENT,
    "command": COMMAND,
    "lookup": COMMAND,
    "accepted": RUN,
    "live": RUN,
    "events": {**RUN, "events": [{"seq": 1, "content": {"n": 1}}]},
    "finished": {"run": "run-1", "tuple": TUPLE, "launcher": LAUNCHER},
    "result": {**RUN, "command": "c-1", "answer": "ok", "result": {"n": 1}, "source": "engine"},
    "evidence": {"id": 1, "kind": "foreign_lock", "body": {"run": "run-1"}},
    "evidence_ack": {"id": 1, "generation": 6},
    "link_ack": {"dispositions": [{"number": 1, "disposition": "applied"}]},
    "event_ack": {"run": "run-1", "epoch": 1, "position": 2, "generation": 6},
    "nack": {"missing": 3},
    "position_query": {"run": "run-1", "epoch": 1},
    "heartbeat": {},
    "open": {"call": 1, "operation": "status", "arguments": {"run": "run-1"}, "budget": 5000},
    "grant": {"call": 1, "credit": 2},
    "cancel": {"call": 1},
    "head": {"call": 1, "length": None, "about": {}},
    "mark": {"call": 1, "cursor": "c", "complete": None},
    "end": {"call": 1},
    "error": {"call": 1, "reason": "busy"},
}


def frame_bytes(frame_type: str, **override: object) -> bytes:
    """A valid frame of `frame_type` with its envelope, `override` replacing or adding fields."""
    spec = frames.SPECS[frame_type]
    body: dict[str, object] = {"type": frame_type, **BODIES[frame_type]}
    if spec.linked:
        body.update(link=7, attempt=2)
    if spec.numbered:
        body.update(number=1)
    body.update(override)
    return codec.canonical_dumps(body)


# --- (1) the frame types, their schemas, numbering and strict decoding -------------------------


def test_the_registry_names_exactly_the_frame_types_p_names() -> None:
    assert set(frames.FRAME_TYPES) == set(EXPECTED_TYPES)
    assert len(frames.FRAME_TYPES) == len(set(frames.FRAME_TYPES))
    assert set(frames.SPECS) == set(EXPECTED_TYPES)


@pytest.mark.parametrize("frame_type", sorted(EXPECTED_TYPES))
def test_numbered_flag_matches_p11(frame_type: str) -> None:
    assert frames.is_numbered(frame_type) is EXPECTED_TYPES[frame_type]
    frame = frames.decode_frame(frame_bytes(frame_type))
    assert frame.type == frame_type
    assert frame.numbered is EXPECTED_TYPES[frame_type]
    assert (frame.number is not None) is EXPECTED_TYPES[frame_type]


@pytest.mark.parametrize("frame_type", sorted(EXPECTED_TYPES))
def test_a_valid_frame_round_trips_to_identical_bytes(frame_type: str) -> None:
    data = frame_bytes(frame_type)
    frame = frames.decode_frame(data)
    assert codec.canonical_dumps({"type": frame.type, **frame.fields}) == data
    # the encoder applies the same schema and gives the bytes a retransmission must repeat
    assert frames.encode_frame(frame_type, **{k: v for k, v in frame.fields.items() if k != "type"}) == data


@pytest.mark.parametrize("frame_type", sorted(EXPECTED_TYPES))
def test_an_unknown_field_is_refused(frame_type: str) -> None:
    with pytest.raises(CodecError) as info:
        frames.decode_frame(frame_bytes(frame_type, surprise=1))
    assert info.value.reason == "unknown_field"


@pytest.mark.parametrize("frame_type", sorted(EXPECTED_TYPES))
def test_every_missing_field_is_refused(frame_type: str) -> None:
    data = codec.decode(frame_bytes(frame_type))
    assert set(data) == set(frames.SPECS[frame_type].schema())
    for name in data:
        partial = {k: v for k, v in data.items() if k != name}
        with pytest.raises(CodecError) as info:
            frames.decode_frame(codec.canonical_dumps(partial))
        assert info.value.reason == "missing_field", (frame_type, name)


def test_only_a_hello_has_no_link_id() -> None:
    """And the frames of the opening, which come before it."""
    unlinked = {"hello", "connect", "join", "challenge", "proof", "proceed", "enrol", "enrolled"}
    assert set(frames.OPENING_TYPES) == unlinked - {"hello"}
    assert {t for t in frames.FRAME_TYPES if not frames.SPECS[t].linked} == unlinked
    with pytest.raises(CodecError) as info:
        frames.decode_frame(frame_bytes("hello", link=1))
    assert info.value.reason == "unknown_field"


@pytest.mark.parametrize("bad", ['"7"', "7.0", "0", "-1", "true", "null", str(2**53)])
def test_link_id_attempt_and_number_must_be_positive_integers(bad: str) -> None:
    for name in ("link", "attempt", "number"):
        data = frame_bytes("assignment").decode().replace(f'"{name}":' + str(_value(name)), f'"{name}":{bad}')
        assert data.encode() != frame_bytes("assignment")
        with pytest.raises(CodecError):
            frames.decode_frame(data)


def _value(name: str) -> int:
    return {"link": 7, "attempt": 2, "number": 1}[name]


def test_positions_may_be_zero_but_epoch_and_seq_may_not() -> None:
    assert frames.decode_frame(frame_bytes("event_ack", position=0))["position"] == 0
    for bad in (0, -1):
        with pytest.raises(CodecError):
            frames.decode_frame(frame_bytes("event_ack", epoch=bad))
        with pytest.raises(CodecError):
            frames.decode_frame(frame_bytes("events", events=[{"seq": bad, "content": {}}]))


def test_nested_objects_refuse_unknown_and_missing_fields_too() -> None:
    bad_events = [{"seq": 1}, {"seq": 1, "content": {}, "extra": 1}]
    for events in bad_events:
        with pytest.raises(CodecError):
            frames.decode_frame(frame_bytes("events", events=[events]))
    with pytest.raises(CodecError) as info:
        frames.decode_frame(frame_bytes("link_ack", dispositions=[{"number": 1, "disposition": "maybe"}]))
    assert info.value.reason == "not_allowed_value"


def test_a_frame_that_is_not_an_object_or_has_no_type_is_refused() -> None:
    for data in (b"[]", b'"hello"', b"1", b"{}", b'{"type":1}'):
        with pytest.raises(CodecError):
            frames.decode_frame(data)


@pytest.mark.parametrize("evidence", [None, 5, True, ["child"], {"kind": "child"}, "", "guess"])
def test_a_tuples_bad_evidence_decodes_and_is_judged_completion_unproven(evidence: object) -> None:
    # P.3: a field the schema types as nullable (a tuple's evidence) is judged by P.9's own rule,
    # never as a codec failure: the frame decodes and the rule holds the run completion_unproven
    frame = frames.decode_frame(frame_bytes("finished", tuple={**TUPLE, "evidence": evidence}))
    assert frame["tuple"]["evidence"] == evidence
    assert frames.tuple_form_cause(frame["tuple"]) == "completion_unproven"


def _nested(depth: int, closed: str = "[]") -> object:
    value: object = 0
    for _ in range(depth):
        value = [value] if closed == "[]" else {"k": value}
    return value


@pytest.mark.parametrize("depth", [98, 99, 1000, 20_000])
@pytest.mark.parametrize("closed", ["[]", "{}"])
def test_no_nesting_in_a_judged_field_is_a_codec_failure(depth: int, closed: str) -> None:
    # P.3: however deep, the field reaches its own rule and never ends the link (two objects enclose it)
    deep = _nested(depth, closed)
    data = frame_bytes("finished", tuple={**TUPLE, "evidence": deep})
    assert frames.peek_envelope(data) == (7, 2)
    frame = frames.decode_frame(data, sender=frames.WORKER)
    assert frame.type == "finished"
    assert frames.tuple_form_cause(frame["tuple"]) == "completion_unproven"
    assert codec.canonical_dumps(frame["tuple"]["evidence"]) == codec.canonical_dumps(deep)
    for name in ("outcome", "evidence", "mark"):
        data = frame_bytes("finished", launcher={**LAUNCHER, name: deep})
        assert frames.peek_envelope(data) == (7, 2)
        assert type(frames.decode_frame(data)["launcher"][name]) is type(deep)


def test_a_tuples_missing_evidence_is_a_codec_failure() -> None:
    with pytest.raises(CodecError) as info:
        frames.decode_frame(frame_bytes("finished", tuple={k: v for k, v in TUPLE.items() if k != "evidence"}))
    assert info.value.reason == "missing_field"


def test_the_codec_rules_still_apply_inside_a_judged_field() -> None:
    good = frame_bytes("finished").decode()
    assert '"evidence":"child"' in good
    for bad in ('"evidence":2.0', '"evidence":NaN', '"evidence":-1'):
        with pytest.raises(CodecError):
            frames.decode_frame(good.replace('"evidence":"child"', bad, 1))


@pytest.mark.parametrize(
    ("outcome", "evidence", "final", "cause"),
    [
        ("succeeded", "child", 3, None),
        ("failed", "record", 0, None),
        ("aborted", "child", 7, None),
        ("aborted", "cancelled", 0, None),
        ("failed", "refused", 0, None),
        ("finished", "child", 3, "completion_unproven"),
        ("failed", "cancelled", 0, "completion_unproven"),
        ("aborted", "refused", 0, "completion_unproven"),
        ("aborted", "cancelled", 2, "completion_unproven"),
        ("succeeded", "cancelled", 0, "completion_unproven"),
    ],
)
def test_the_tuple_form_rule(outcome: str, evidence: str, final: int, cause: str | None) -> None:
    completion = {**TUPLE, "outcome": outcome, "evidence": evidence, "final": final}
    frame = frames.decode_frame(frame_bytes("finished", tuple=completion))
    assert frames.tuple_form_cause(frame["tuple"]) == cause


def test_the_launchers_readings_are_judged_not_decoded() -> None:
    for launcher in (
        {"state": "live", "outcome": None, "evidence": None, "mark": None},
        {"state": "exited", "outcome": "succeeded", "evidence": "child", "mark": {"count": 3, "bytes": 30, "hash": "h"}},
        {"state": "unreadable", "outcome": 5, "evidence": ["x"], "mark": "torn"},
    ):
        assert frames.decode_frame(frame_bytes("finished", launcher=launcher))["launcher"] == launcher
    for name in ("state", "outcome", "evidence", "mark"):
        partial = {k: v for k, v in LAUNCHER.items() if k != name}
        with pytest.raises(CodecError) as info:
            frames.decode_frame(frame_bytes("finished", launcher=partial))
        assert info.value.reason == "missing_field"


@pytest.mark.parametrize("name", ["epoch", "final"])
def test_a_tuples_numbers_are_never_null(name: str) -> None:
    with pytest.raises(CodecError):
        frames.decode_frame(frame_bytes("finished", tuple={**TUPLE, name: None}))


def test_numeric_null_is_allowed_only_as_catalogue_and_generation_of_an_unbound_hello() -> None:
    unbound = frames.decode_frame(frame_bytes("hello", catalogue=None, generation=None))
    assert unbound["catalogue"] is None and unbound["generation"] is None
    # one without the other is not an unbound worker
    for override in ({"catalogue": None}, {"generation": None}):
        with pytest.raises(CodecError) as info:
            frames.decode_frame(frame_bytes("hello", **override))
        assert info.value.reason == "null_not_together"
    # no other numeric field of any frame takes null
    for frame_type in EXPECTED_TYPES:
        body = codec.decode(frame_bytes(frame_type))
        for name in body:
            if (frame_type, name) in {("hello", "catalogue"), ("hello", "generation")}:
                continue
            if isinstance(body[name], int) and not isinstance(body[name], bool):
                with pytest.raises(CodecError):
                    frames.decode_frame(codec.canonical_dumps({**body, name: None}))


def test_the_codec_rules_apply_inside_every_frame() -> None:
    good = frame_bytes("nack").decode()
    for bad in (good.replace('"missing":3', '"missing":3.0'), good.replace('"missing":3', '"missing":NaN')):
        with pytest.raises(CodecError):
            frames.decode_frame(bad)
    with pytest.raises(CodecError) as info:
        frames.decode_frame('{"type":"heartbeat","type":"heartbeat","link":1,"attempt":1}')
    assert info.value.reason == "duplicate_key"


def test_sender_direction_is_enforced_when_given() -> None:
    frames.decode_frame(frame_bytes("accepted"), sender=frames.WORKER)
    frames.decode_frame(frame_bytes("heartbeat"), sender=frames.CONTROLLER)
    frames.decode_frame(frame_bytes("heartbeat"), sender=frames.WORKER)
    with pytest.raises(FrameRefusal) as info:
        frames.decode_frame(frame_bytes("accepted"), sender=frames.CONTROLLER)
    assert info.value.reason == "wrong_sender"
    with pytest.raises(FrameRefusal):
        frames.decode_frame(frame_bytes("assignment"), sender=frames.WORKER)


def test_an_unknown_frame_type_is_refused_with_a_reason() -> None:
    with pytest.raises(FrameRefusal) as info:
        frames.decode_frame(b'{"type":"gossip","link":1,"attempt":1}')
    assert info.value.reason == "unknown_frame_type"
    with pytest.raises(FrameRefusal):
        frames.encode_frame("gossip")


def test_the_envelope_peek_needs_a_decodable_link_id_and_attempt() -> None:
    assert frames.peek_envelope(frame_bytes("heartbeat")) == (7, 2)
    for data in (b"[]", b"{}", b'{"link":1}', b'{"attempt":1}', b'{"link":"1","attempt":1}', b'{"link":1,"attempt":0}', b"xx"):
        with pytest.raises(CodecError):
            frames.peek_envelope(data)


@pytest.mark.parametrize(
    "beside",
    [
        '"type":"x","type":"y"',
        '"n":2.0,"m":-1,"o":NaN',
        '"text":"}],\\"link\\":9","nested":{"link":1,"link":2}',
        '"deep":' + "[" * 100_000 + "-1" + "]" * 100_000,
        r'"text":"\q"',
        r'"text":"\u12"',
        r'"text":"\\\"","more":"\\"',
        '"text":"a\nb"',
        r'"te\qxt":1',
        '"text"',
        '"x":',
        '"x":]',
        "junk",
        "",
    ],
)
def test_the_envelope_peek_leaves_the_rest_of_the_object_unread(beside: str) -> None:
    assert frames.peek_envelope(f'{{{beside},"link":7, "attempt":2}}') == (7, 2)
    assert frames.peek_envelope(f'{{"link":7, "attempt":2 ,{beside}}}') == (7, 2)


@pytest.mark.parametrize("rest", ["} x", "}}", ",", ',"x":[', ',"x":"', ',"x":"\\', ',"x":[}', ',"link'])
def test_the_envelope_peek_reads_no_further_than_a_whole_envelope(rest: str) -> None:
    data = '{"link":7,"attempt":2' + rest
    assert frames.peek_envelope(data) == (7, 2)
    with pytest.raises(CodecError):
        codec.decode(data)


@pytest.mark.parametrize(
    "data",
    [
        '{"link":7,"attempt":2',
        '{"link":7,"x":"\\","attempt":2}',
        '{"link":7,"x":["attempt":2}',
        '{"link":7,"x":{"attempt":2}}',
        '{"link":7} {"attempt":2}',
        '{"link":7,"attempt":2 "x":1}',
        '{"link":7,"li\\u006ek":7,"attempt":2}',
        '{"link":2.0,"attempt":2}',
        '{"link":{},"attempt":2}',
        '{"link":9007199254740992,"attempt":2}',
        b'{"link":7,"attempt":2,"x":"\xff"}',
    ],
)
def test_the_envelope_peek_refuses_an_envelope_it_cannot_read_whole(data: str | bytes) -> None:
    with pytest.raises(CodecError):
        frames.peek_envelope(data)


def test_encode_refuses_what_decode_would() -> None:
    with pytest.raises(CodecError):
        frames.encode_frame("heartbeat", link=1, attempt=1, extra=1)
    with pytest.raises(CodecError):
        frames.encode_frame("nack", link=1, attempt=1, missing=1.5)


@pytest.mark.parametrize("frame_type", ["welcome", "assignment", "resend", "command", "lookup", "evidence_ack", "event_ack"])
def test_every_frame_a_commit_causes_carries_its_generation(frame_type: str) -> None:
    # P.3: every frame a commit causes carries its generation, at least 1, never null or absent
    assert "generation" in frames.SPECS[frame_type].fields
    assert frames.SPECS[frame_type].sender == frames.CONTROLLER
    frame = frames.decode_frame(frame_bytes(frame_type, generation=4))
    assert frame["generation"] == 4
    for bad in (0, None, "4", True):
        with pytest.raises(CodecError):
            frames.decode_frame(frame_bytes(frame_type, generation=bad))
    body = codec.decode(frame_bytes(frame_type))
    del body["generation"]
    with pytest.raises(CodecError) as info:
        frames.decode_frame(codec.canonical_dumps(body))
    assert info.value.reason == "missing_field"


@pytest.mark.parametrize("frame_type", ["command", "lookup"])
@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        ('{"n":2.0}', "number_not_integer"),
        ('{"n":1e2}', "number_not_integer"),
        ('{"n":NaN}', "number_not_finite"),
        ('{"n":-1}', "number_out_of_range"),
        ('{"a":1,"a":2}', "duplicate_key"),
        ('{"b":1,"a":2}', "not_canonical"),
        ('{"a": 1}', "not_canonical"),
        ("[1]", "not_object"),
        ("not json", "invalid_json"),
    ],
)
def test_command_arguments_obey_the_codec_in_the_frame(frame_type: str, arguments: str, reason: str) -> None:
    with pytest.raises(CodecError) as info:
        frames.decode_frame(frame_bytes(frame_type, arguments=arguments))
    assert info.value.reason == reason


@pytest.mark.parametrize("frame_type", ["command", "lookup"])
def test_canonical_command_arguments_decode_unchanged(frame_type: str) -> None:
    arguments = codec.canonical_arguments({"z": [1, {"y": None}], "a": "x"}).decode()
    frame = frames.decode_frame(frame_bytes(frame_type, arguments=arguments))
    assert frame["arguments"] == arguments
    assert codec.decode_arguments(frame["arguments"].encode()) == {"z": [1, {"y": None}], "a": "x"}


# --- (2) the protocol version in hello ----------------------------------------------------------


def test_hello_carries_the_protocol_version() -> None:
    assert "version" in frames.SPECS["hello"].fields
    hello = frames.decode_frame(frame_bytes("hello"))
    assert hello["version"] == frames.PROTOCOL_VERSION
    assert frames.PROTOCOL_VERSION in frames.SUPPORTED_VERSIONS
    frames.check_hello_version(hello)


# versions 2 and 3 were and are this protocol's, so the cases that were they take others under the same ids
@pytest.mark.parametrize("version", [pytest.param(1, id="2"), pytest.param(4, id="3"), 9999])
def test_an_unsupported_version_is_refused_with_a_reason(version: int) -> None:
    assert version not in frames.SUPPORTED_VERSIONS
    with pytest.raises(FrameRefusal) as info:
        frames.check_version(version)
    assert info.value.reason == "unsupported_version"
    assert str(version) in info.value.detail
    with pytest.raises(FrameRefusal) as info:
        frames.decode_frame(frame_bytes("hello", version=version))
    assert info.value.reason == "unsupported_version"


def test_a_hello_of_another_version_is_refused_by_version_even_with_other_fields() -> None:
    future = codec.canonical_dumps({"type": "hello", "version": 4, "novelty": [1]})
    with pytest.raises(FrameRefusal) as info:
        frames.decode_frame(future)
    assert info.value.reason == "unsupported_version"
    assert frames.PROTOCOL_VERSION == 3


def test_a_missing_or_malformed_version_is_a_codec_failure() -> None:
    body = codec.decode(frame_bytes("hello"))
    with pytest.raises(CodecError) as info:
        frames.decode_frame(codec.canonical_dumps({k: v for k, v in body.items() if k != "version"}))
    assert info.value.reason == "missing_field"
    for bad in ("1", 0, None, True):
        with pytest.raises(CodecError):
            frames.decode_frame(codec.canonical_dumps({**body, "version": bad}))


def test_the_version_check_names_a_non_hello() -> None:
    with pytest.raises(FrameRefusal):
        frames.check_hello_version(frames.decode_frame(frame_bytes("heartbeat")))


def test_the_welcome_echoes_a_version_too() -> None:
    assert frames.decode_frame(frame_bytes("welcome"))["version"] == 3


# --- (3) the retired types ----------------------------------------------------------------------

# the names version 1 reserved: version 2 reserves neither, and refuses both (C.6)
RETIRED = ["log", "service"]


@pytest.mark.parametrize("reserved", RETIRED)
def test_reserved_frame_types_are_refused_with_a_reason(reserved: str) -> None:
    """A name that was reserved is refused as any other undefined type is, whatever it carries."""
    assert reserved not in frames.FRAME_TYPES
    assert reserved not in frames.SPECS
    for data in (
        f'{{"type":"{reserved}"}}',
        f'{{"type":"{reserved}","link":1,"attempt":1,"anything":[1,2]}}',
        f'{{"link":1,"attempt":1,"number":2,"type":"{reserved}","message":"x"}}',
    ):
        with pytest.raises(FrameRefusal) as info:
            frames.decode_frame(data)
        assert info.value.reason == "unknown_frame_type"
        assert reserved in info.value.detail
    with pytest.raises(FrameRefusal) as info:
        frames.encode_frame(reserved, link=1, attempt=1)
    assert info.value.reason == "unknown_frame_type"


def test_reserved_set_is_exactly_log_and_service() -> None:
    """The reserved set retired with its two names: no set and no reason of its own are left."""
    assert not hasattr(frames, "RESERVED_FRAME_TYPES")
    assert set(frames.REFUSAL_REASONS) == {"unsupported_version", "unknown_frame_type", "wrong_sender"}


@pytest.mark.parametrize("retired", RETIRED)
def test_a_retired_type_is_refused_without_remaining_reserved(retired: str) -> None:
    with pytest.raises(FrameRefusal) as info:
        frames.decode_frame(f'{{"type":"{retired}"}}')
    assert info.value.reason == "unknown_frame_type"
    assert retired not in frames.FRAME_TYPES
    assert retired not in getattr(frames, "RESERVED_FRAME_TYPES", ())


@pytest.mark.parametrize("sender", [frames.WORKER, frames.CONTROLLER])
@pytest.mark.parametrize("retired", RETIRED)
def test_a_retired_type_has_no_sender(retired: str, sender: str) -> None:
    """Neither side may send it, and the refusal is of the type, not of the side."""
    with pytest.raises(FrameRefusal) as info:
        frames.decode_frame(f'{{"type":"{retired}","link":1,"attempt":1}}', sender=sender)
    assert info.value.reason == "unknown_frame_type"


@pytest.mark.parametrize("version", [1, 2, 3])
@pytest.mark.parametrize("retired", RETIRED)
def test_a_retired_type_is_not_judged_by_a_version(retired: str, version: int) -> None:
    """Only `connect`, `join` and `hello` are judged by version first: a retired name is not one."""
    with pytest.raises(FrameRefusal) as info:
        frames.decode_frame(f'{{"type":"{retired}","version":{version}}}')
    assert info.value.reason == "unknown_frame_type"
