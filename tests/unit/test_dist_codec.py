"""The canonical JSON and value codec of P.3: every numeric and structural refusal."""

from __future__ import annotations

import pytest

from ralphd.dist.protocol import codec
from ralphd.dist.protocol.codec import CodecError

TWO53 = 2**53

# a field required to be >= 1 (epoch) and one >= 0 (position), fed each bad value's JSON text
BAD_POS = ["2.0", '"2"', "true", "null", "0", "-1", str(TWO53), "NaN", "1e2", "-0", "[]", "{}"]
BAD_UINT = ["2.0", '"2"', "true", "null", "-1", str(TWO53), "NaN", "Infinity", "-Infinity", "1E3"]


def _frame(value: str) -> bytes:
    return b'{"epoch":' + value.encode() + b"}"


@pytest.mark.parametrize("text", BAD_POS)
def test_positive_field_refuses(text: str) -> None:
    with pytest.raises(CodecError):
        codec.decode_object(_frame(text), {"epoch": codec.POS})


@pytest.mark.parametrize("text", BAD_UINT)
def test_unsigned_field_refuses(text: str) -> None:
    with pytest.raises(CodecError):
        codec.decode_object(_frame(text), {"epoch": codec.UINT})


@pytest.mark.parametrize("text", ["1", "7", str(TWO53 - 1)])
def test_positive_field_accepts(text: str) -> None:
    assert codec.decode_object(_frame(text), {"epoch": codec.POS}) == {"epoch": int(text)}


def test_unsigned_field_accepts_zero_and_the_top() -> None:
    assert codec.decode_object(_frame("0"), {"epoch": codec.UINT}) == {"epoch": 0}
    top = str(TWO53 - 1)
    assert codec.decode_object(_frame(top), {"epoch": codec.UINT}) == {"epoch": TWO53 - 1}


def test_refusal_reasons_are_stable() -> None:
    cases = {
        "2.0": "number_not_integer",
        "NaN": "number_not_finite",
        str(TWO53): "number_out_of_range",
        "-1": "number_out_of_range",
        '"2"': "not_integer",
        "true": "not_integer",
        "null": "not_integer",
        "0": "number_out_of_range",
    }
    for text, reason in cases.items():
        with pytest.raises(CodecError) as info:
            codec.decode_object(_frame(text), {"epoch": codec.POS})
        assert info.value.reason == reason, text


def test_huge_integer_is_refused_without_converting() -> None:
    with pytest.raises(CodecError) as info:
        codec.decode("1" * 6000)
    assert info.value.reason == "number_out_of_range"


def test_duplicate_key_refused_at_any_depth() -> None:
    for data in (b'{"a":1,"a":2}', b'{"x":{"a":1,"a":1}}', b'[{"a":1,"a":2}]'):
        with pytest.raises(CodecError) as info:
            codec.decode(data)
        assert info.value.reason == "duplicate_key"


@pytest.mark.parametrize("text", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_refused_anywhere(text: str) -> None:
    for data in (text, f"[{text}]", f'{{"a":{text}}}'):
        with pytest.raises(CodecError) as info:
            codec.decode(data)
        assert info.value.reason == "number_not_finite"


def test_invalid_utf8_refused() -> None:
    for data in (b'{"a":"\xff"}', b'"\xc3"', b'{"\xe9":1}'):
        with pytest.raises(CodecError) as info:
            codec.decode(data)
        assert info.value.reason == "invalid_utf8"


def test_lone_surrogate_escape_refused() -> None:
    for data in (b'"\\ud800"', b'{"\\udc00":1}', b'["ok","\\ud83d"]'):
        with pytest.raises(CodecError) as info:
            codec.decode(data)
        assert info.value.reason == "invalid_utf8"
    assert codec.decode(b'"\\ud83d\\ude00"') == "\U0001f600"


def test_byte_order_mark_and_trailing_content_refused() -> None:
    for data in (b'\xef\xbb\xbf{"a":1}', b'{"a":1} x', b"", b"{"):
        with pytest.raises(CodecError):
            codec.decode(data)


def test_deep_nesting_is_a_codec_error() -> None:
    with pytest.raises(CodecError):
        codec.decode(b"[" * 100000 + b"]" * 100000)


def _nested(depth: int, inner: object = 0) -> object:
    value = inner
    for level in range(depth):
        value = [value] if level % 2 else {"k": value}
    return value


def test_nesting_is_bounded_the_same_way_in_both_directions() -> None:
    deepest = _nested(codec.MAX_NESTING)
    data = codec.canonical_dumps(deepest)
    assert codec.decode_canonical(data) == deepest
    # one level more, around the interpreter's default recursion limit, and far beyond it
    for depth in (codec.MAX_NESTING + 1, 400, 900, 990, 1000, 1100, 5000):
        text = b'{"k":' * depth + b"0" + b"}" * depth
        for refuse in (codec.decode, codec.decode_canonical, codec.decode_arguments):
            with pytest.raises(CodecError) as info:
                refuse(text)
            assert info.value.reason == "invalid_json"
        with pytest.raises(CodecError) as info:
            codec.canonical_dumps(_nested(depth))
        assert info.value.reason == "invalid_json"
    loop: list[object] = []
    loop.append(loop)
    with pytest.raises(CodecError):
        codec.canonical_dumps(loop)


def test_a_deeply_nested_value_in_a_typed_field_is_a_codec_error() -> None:
    for depth in (codec.MAX_NESTING - 1, 1000):
        for field in (codec.POS, codec.STR, codec.nullable(codec.UINT)):
            with pytest.raises(CodecError):
                codec.decode_object(b'{"n":' + b"[" * depth + b"]" * depth + b"}", {"n": field})


def test_unknown_and_missing_fields_refused() -> None:
    fields = {"epoch": codec.POS, "seq": codec.POS}
    with pytest.raises(CodecError) as info:
        codec.decode_object(b'{"epoch":1,"seq":1,"extra":1}', fields)
    assert info.value.reason == "unknown_field"
    with pytest.raises(CodecError) as info:
        codec.decode_object(b'{"epoch":1}', fields)
    assert info.value.reason == "missing_field"
    with pytest.raises(CodecError) as info:
        codec.decode_object(b"[1]", fields)
    assert info.value.reason == "not_object"


def test_nullable_numeric_only_where_declared() -> None:
    fields = {"generation": codec.nullable(codec.POS), "catalogue": codec.nullable(codec.STR)}
    ok = codec.decode_object(b'{"generation":null,"catalogue":null}', fields)
    assert ok == {"generation": None, "catalogue": None}
    for bad in ('"3"', "0", "2.0", "true", "-1", str(TWO53)):
        with pytest.raises(CodecError):
            codec.decode_object(f'{{"generation":{bad},"catalogue":null}}', fields)
    with pytest.raises(CodecError):
        codec.decode_object(b'{"generation":null,"catalogue":5}', fields)


def test_string_field_refuses_non_strings() -> None:
    for bad in ("1", "null", "true", "[]"):
        with pytest.raises(CodecError):
            codec.decode_object(f'{{"id":{bad}}}', {"id": codec.STR})


# --- canonical bytes ---------------------------------------------------------------------------


def test_canonical_form_is_sorted_compact_utf8() -> None:
    value = {"b": [1, {"z": None, "a": True}], "a": "é", "c": "snow☃"}
    data = codec.canonical_dumps(value)
    assert data == '{"a":"é","b":[1,{"a":true,"z":null}],"c":"snow☃"}'.encode()
    assert b" " not in data and b"\\u" not in data


def test_canonical_round_trip_is_byte_identical() -> None:
    values = [
        {},
        [],
        {"b": 2, "a": {"d": [0, 1, TWO53 - 1], "c": "x"}},
        {"k": "line\nbreak \"quoted\" \\ tab\t", "u": "\U0001f600"},
        [None, True, False, "s"],
    ]
    for value in values:
        data = codec.canonical_dumps(value)
        assert codec.decode(data) == value
        assert codec.canonical_dumps(codec.decode(data)) == data
        assert codec.decode_canonical(data) == value


def test_equal_values_have_equal_bytes_whatever_the_order() -> None:
    a = codec.canonical_dumps({"x": 1, "y": {"b": 1, "a": 2}})
    b = codec.canonical_dumps({"y": {"a": 2, "b": 1}, "x": 1})
    assert a == b


def test_decode_canonical_refuses_non_canonical_bytes() -> None:
    for data in (b'{"b":1,"a":2}', b'{"a": 1}', b'{"a":1}\n', b'{"a":"\\u00e9"}'):
        with pytest.raises(CodecError) as info:
            codec.decode_canonical(data)
        assert info.value.reason == "not_canonical"


@pytest.mark.parametrize(
    "value", [2.0, float("nan"), float("inf"), -1, TWO53, {"a": 2.5}, [1, -3], {"a": {"b": TWO53}}]
)
def test_encoder_refuses_what_the_decoder_refuses(value: object) -> None:
    with pytest.raises(CodecError):
        codec.canonical_dumps(value)


def test_encoder_refuses_odd_structures() -> None:
    for value in ({1: "a"}, {"a": object()}, {"a": {1, 2}}, "\ud800"):
        with pytest.raises(CodecError):
            codec.canonical_dumps(value)


# --- the same refusals inside canonical command arguments ---------------------------------------

ARG_FIELDS = {"count": codec.POS, "offset": codec.UINT, "note": codec.STR}


def _args(count: str = "1", offset: str = "0", note: str = '"n"') -> bytes:
    return f'{{"count":{count},"note":{note},"offset":{offset}}}'.encode()


def test_arguments_round_trip() -> None:
    args = {"count": 3, "offset": 0, "note": "n"}
    data = codec.canonical_arguments(args)
    assert data == _args("3")
    assert codec.decode_arguments(data, ARG_FIELDS) == args
    assert codec.decode_arguments(data) == args


@pytest.mark.parametrize("text", BAD_POS)
def test_argument_positive_refusals(text: str) -> None:
    with pytest.raises(CodecError):
        codec.decode_arguments(_args(count=text), ARG_FIELDS)


@pytest.mark.parametrize("text", BAD_UINT)
def test_argument_unsigned_refusals(text: str) -> None:
    with pytest.raises(CodecError):
        codec.decode_arguments(_args(offset=text), ARG_FIELDS)


@pytest.mark.parametrize("text", ["2.0", "-1", str(TWO53), "NaN", "Infinity", "1e2"])
def test_argument_numbers_refused_even_without_a_schema(text: str) -> None:
    with pytest.raises(CodecError):
        codec.decode_arguments(f'{{"n":{text}}}'.encode())
    with pytest.raises(CodecError):
        codec.decode_arguments(f'{{"n":[{text}]}}'.encode())


def test_argument_duplicate_key_and_utf8_refused() -> None:
    with pytest.raises(CodecError) as info:
        codec.decode_arguments(b'{"a":1,"a":1}')
    assert info.value.reason == "duplicate_key"
    with pytest.raises(CodecError) as info:
        codec.decode_arguments(b'{"a":"\xff"}')
    assert info.value.reason == "invalid_utf8"


def test_arguments_must_be_a_canonical_object() -> None:
    for data in (b"[1]", b"1", b'{"b":1,"a":1}'):
        with pytest.raises(CodecError):
            codec.decode_arguments(data)


def test_argument_encoder_refuses_bad_numbers() -> None:
    for bad in (2.0, -1, TWO53, float("nan")):
        with pytest.raises(CodecError):
            codec.canonical_arguments({"count": bad})
    with pytest.raises(CodecError):
        codec.canonical_arguments([1])  # type: ignore[arg-type]
