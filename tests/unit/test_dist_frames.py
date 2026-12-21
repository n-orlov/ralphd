"""P.3, P.11, Decisions 5 and 7: frame types, link ids and numbers, versioning, reserved types."""

from __future__ import annotations

import pytest

from ralphd.dist.protocol import codec, frames
from ralphd.dist.protocol.codec import CodecError
from ralphd.dist.protocol.frames import FrameRefusal

# the frame types P names, and which of them change durable state at the receiver (are numbered)
EXPECTED_TYPES = {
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
}
COMMAND = {"command": "c-1", "run": "run-1", "epoch": 1, "assignment": "asg-1", "kind": "note", "arguments": "{}"}
HELLO = {
    "type": "hello",
    "version": 1,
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

BODIES = {
    "hello": HELLO,
    "welcome": {"version": 1, "catalogue": "cat-1", "generation": 4, "positions": []},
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
    "evidence_ack": {"id": 1},
    "link_ack": {"dispositions": [{"number": 1, "disposition": "applied"}]},
    "event_ack": {"run": "run-1", "epoch": 1, "position": 2},
    "nack": {"missing": 3},
    "position_query": {"run": "run-1", "epoch": 1},
    "heartbeat": {},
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
    assert not frames.SPECS["hello"].linked
    assert all(frames.SPECS[t].linked for t in frames.FRAME_TYPES if t != "hello")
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


def test_a_tuples_null_evidence_is_judged_by_its_own_rule_not_the_codec() -> None:
    nulled = {**TUPLE, "evidence": None}
    frame = frames.decode_frame(frame_bytes("finished", tuple=nulled))
    assert frame["tuple"]["evidence"] is None  # decoded; P.9's rule (completion_unproven) judges it later
    # a missing evidence is a codec failure, a null is not; a number there is neither a string nor null
    with pytest.raises(CodecError) as info:
        frames.decode_frame(frame_bytes("finished", tuple={k: v for k, v in TUPLE.items() if k != "evidence"}))
    assert info.value.reason == "missing_field"
    with pytest.raises(CodecError):
        frames.decode_frame(frame_bytes("finished", tuple={**TUPLE, "evidence": 5}))
    # the launcher's own optional readings are nullable the same way
    launcher = {"state": "live", "outcome": None, "evidence": None, "mark": None}
    assert frames.decode_frame(frame_bytes("finished", launcher=launcher))["launcher"] == launcher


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


def test_encode_refuses_what_decode_would() -> None:
    with pytest.raises(CodecError):
        frames.encode_frame("heartbeat", link=1, attempt=1, extra=1)
    with pytest.raises(CodecError):
        frames.encode_frame("nack", link=1, attempt=1, missing=1.5)


# --- (2) the protocol version in hello ----------------------------------------------------------


def test_hello_carries_the_protocol_version() -> None:
    assert "version" in frames.SPECS["hello"].fields
    hello = frames.decode_frame(frame_bytes("hello"))
    assert hello["version"] == frames.PROTOCOL_VERSION
    assert frames.PROTOCOL_VERSION in frames.SUPPORTED_VERSIONS
    frames.check_hello_version(hello)


@pytest.mark.parametrize("version", [2, 3, 9999])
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
    future = codec.canonical_dumps({"type": "hello", "version": 2, "novelty": [1]})
    with pytest.raises(FrameRefusal) as info:
        frames.decode_frame(future)
    assert info.value.reason == "unsupported_version"
    assert frames.PROTOCOL_VERSION == 1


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
    assert frames.decode_frame(frame_bytes("welcome"))["version"] == 1


# --- (3) the reserved types ---------------------------------------------------------------------


@pytest.mark.parametrize("reserved", ["log", "service"])
def test_reserved_frame_types_are_refused_with_a_reason(reserved: str) -> None:
    assert reserved in frames.RESERVED_FRAME_TYPES
    assert reserved not in frames.FRAME_TYPES
    for data in (
        f'{{"type":"{reserved}"}}',
        f'{{"type":"{reserved}","link":1,"attempt":1,"anything":[1,2]}}',
        f'{{"link":1,"attempt":1,"number":2,"type":"{reserved}","message":"x"}}',
    ):
        with pytest.raises(FrameRefusal) as info:
            frames.decode_frame(data)
        assert info.value.reason == "reserved_frame_type"
        assert reserved in info.value.detail
    with pytest.raises(FrameRefusal) as info:
        frames.encode_frame(reserved, link=1, attempt=1)
    assert info.value.reason == "reserved_frame_type"


def test_reserved_set_is_exactly_log_and_service() -> None:
    assert set(frames.RESERVED_FRAME_TYPES) == {"log", "service"}
    assert set(frames.REFUSAL_REASONS) >= {"unsupported_version", "reserved_frame_type"}
