"""E.1: the run service's frames, its data frame and the call ids of a link."""

from __future__ import annotations

import pytest

from ralphd.dist.protocol import calls, frames
from ralphd.dist.protocol.codec import CodecError

SENDERS = {
    "open": frames.CONTROLLER, "grant": frames.CONTROLLER, "cancel": frames.CONTROLLER,
    "head": frames.WORKER, "mark": frames.WORKER, "end": frames.WORKER, "error": frames.WORKER,
}


def test_the_service_s_frames_carry_link_and_attempt_and_no_number() -> None:
    assert frames.SERVICE_TYPES == tuple(SENDERS)
    for name, sender in SENDERS.items():
        spec = frames.SPECS[name]
        assert (spec.sender, spec.linked, spec.numbered) == (sender, True, False), name
        assert set(spec.schema()) >= {"type", "link", "attempt", "call"}, name


def test_a_data_frame_is_a_call_id_of_8_bytes_and_at_most_16_kib() -> None:
    assert frames.encode_data(258, b"ab") == b"\0\0\0\0\0\0\x01\x02ab"
    assert frames.decode_data(b"\0\0\0\0\0\0\x01\x02ab") == (258, b"ab")
    assert frames.decode_data(frames.encode_data(1, b"")) == (1, b"")
    body = b"x" * 16384
    assert frames.decode_data(frames.encode_data(1, body)) == (1, body)
    with pytest.raises(CodecError, match="data_frame_too_long"):
        frames.encode_data(1, body + b"x")
    with pytest.raises(CodecError, match="data_frame_too_long"):
        frames.decode_data(frames.encode_data(1, body) + b"x")
    with pytest.raises(CodecError, match="data_frame_too_short"):
        frames.decode_data(b"\0" * 7)


@pytest.mark.parametrize("message, found", [
    ('{"attempt":1,"link":1,"type":"end"}', "end"),
    ('{ "type" : "open", "arguments": "\\q"', "open"),
    ('{"type":"heartbeat"}', None),
    ('{"arguments":{"type":"end"},"type":"command"}', None),
    ('{"type":"service"}', None),
    ("not a frame", None),
    (b"\0" * 9, None),
])
def test_the_type_of_a_service_frame_is_read_without_decoding_it(message, found) -> None:
    assert frames.service_type(message) == found


def test_call_ids_rise_by_one_and_tell_a_call_that_is_over_from_one_never_opened() -> None:
    one, got = calls.Calls(), []
    assert [one.issue(got.append), one.issue(got.append)] == [1, 2]
    one.take(1, "a")
    one.over(1)
    one.over(1)
    one.take(1, "dropped")
    one.take(2, "b")
    assert got == ["a", "b"]
    for never in (0, 3):
        with pytest.raises(calls.CallError):
            one.take(never, "c")
    for turn in (2, 4):
        with pytest.raises(calls.CallError):
            one.opened(turn, got.append)
    one.opened(3, got.append)
    one.take(3, "c")
    assert got == ["a", "b", "c"] and one.issued == 3
    with pytest.raises(calls.CallError):
        calls.Calls().take(1, "a new link knows no call of another")
