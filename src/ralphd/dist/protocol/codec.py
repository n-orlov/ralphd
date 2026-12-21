"""Canonical JSON and the value codec (PRD P.3) [`codec_before_compare`].

Every frame and every stored or received command argument is decoded here before anything is
compared. The rules, in one place:

* Canonical JSON is sorted keys, no whitespace, UTF-8 (`canonical_dumps`), so equal values have
  equal bytes.
* A number is a JSON integer in [0, 2**53). A float form (`2.0`, `1e2`), a negative number, a
  value at or above 2**53, `NaN` and the infinities are refused wherever they appear.
* A duplicate object key, invalid UTF-8 (including a lone surrogate escape), a byte order mark and
  trailing content are refused.
* Arrays and objects nest at most `MAX_NESTING` deep. The bound is the codec's own, the same when
  encoding and decoding, so no answer depends on the interpreter's recursion limit.
* A schema (`decode_object`) types each field: `UINT` (at least 0, `0` meaning none), `POS` (at
  least 1), `STR`, `ANY` (opaque, judged by its own rule later) or `nullable(...)`. A string, a
  boolean or `null` where a number is required is a refusal, as is an unknown or a missing field.

All refusals raise `CodecError`; its `reason` is a stable token.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

INT_LIMIT = 2**53  # numbers are integers in [0, INT_LIMIT)
MAX_NESTING = 100  # arrays and objects inside one another; a scalar is 0 deep

_INT_TOKEN = re.compile(r"(0|[1-9][0-9]*)\Z")


class CodecError(ValueError):
    """A value the codec refuses; `reason` names the rule."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


# ---------------------------------------------------------------------------------------------
# decoding


def _parse_int(token: str) -> int:
    if not _INT_TOKEN.match(token):
        raise CodecError("number_out_of_range", "negative or non-canonical integer")
    if len(token) > 16:  # 2**53 has 16 digits; anything longer is out of range
        raise CodecError("number_out_of_range", "integer at or above 2**53")
    value = int(token)
    if value >= INT_LIMIT:
        raise CodecError("number_out_of_range", "integer at or above 2**53")
    return value


def _parse_float(token: str) -> Any:
    raise CodecError("number_not_integer", f"float form {token!r}")


def _parse_constant(token: str) -> Any:
    raise CodecError("number_not_finite", token)


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise CodecError("duplicate_key", key)
        result[key] = value
    return result


def _too_deep() -> CodecError:
    return CodecError("invalid_json", f"nested more than {MAX_NESTING} deep")


def _check_nesting(value: Any) -> None:
    # level by level, never recursively: this is what bounds every recursive walk after it
    level = [value]
    for _ in range(MAX_NESTING + 1):
        inner: list[Any] = []
        nested = False
        for item in level:
            if isinstance(item, Mapping):
                nested = True
                inner.extend(item.values())
            elif isinstance(item, (list, tuple)):
                nested = True
                inner.extend(item)
        if not nested:
            return
        level = inner
    raise _too_deep()


def _check_strings(value: Any) -> None:
    """Refuse a string that cannot be encoded as UTF-8 (a lone surrogate escape)."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:
                raise CodecError("invalid_utf8", "lone surrogate") from None
        elif isinstance(item, dict):
            for key, child in item.items():
                _check_strings(key)
                stack.append(child)
        elif isinstance(item, list):
            stack.extend(item)


def decode(data: bytes | bytearray | memoryview | str) -> Any:
    """Decode one JSON document strictly; raise `CodecError` for anything the codec refuses."""
    if isinstance(data, str):
        try:
            data.encode("utf-8")
        except UnicodeEncodeError:
            raise CodecError("invalid_utf8", "lone surrogate") from None
        text = data
    else:
        try:
            text = bytes(data).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CodecError("invalid_utf8", str(exc)) from None
    if text.startswith("﻿"):
        raise CodecError("invalid_json", "byte order mark")
    try:
        value = json.loads(
            text,
            object_pairs_hook=_pairs,
            parse_int=_parse_int,
            parse_float=_parse_float,
            parse_constant=_parse_constant,
        )
    except CodecError:
        raise
    except RecursionError:
        raise _too_deep() from None
    except ValueError as exc:
        raise CodecError("invalid_json", str(exc)) from None
    _check_nesting(value)
    _check_strings(value)
    return value


# ---------------------------------------------------------------------------------------------
# encoding


def _validate_for_encoding(value: Any) -> None:
    if value is None or isinstance(value, (bool, str)):
        return
    if isinstance(value, int):
        if not 0 <= value < INT_LIMIT:
            raise CodecError("number_out_of_range", "integer outside [0, 2**53)")
        return
    if isinstance(value, float):
        raise CodecError("number_not_integer", repr(value))
    if isinstance(value, (list, tuple)):
        for item in value:
            _validate_for_encoding(item)
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise CodecError("invalid_json", f"non-string key {key!r}")
            _validate_for_encoding(item)
        return
    raise CodecError("invalid_json", f"unsupported type {type(value).__name__}")


def canonical_dumps(value: Any) -> bytes:
    """Canonical JSON bytes: sorted keys, no whitespace, UTF-8; refuses what `decode` would."""
    _check_nesting(value)
    try:
        _validate_for_encoding(value)
        text = json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
        return text.encode("utf-8")
    except UnicodeEncodeError:
        raise CodecError("invalid_utf8", "lone surrogate") from None
    except RecursionError:
        raise _too_deep() from None


def decode_canonical(data: bytes | bytearray | memoryview) -> Any:
    """Decode `data`, which must be byte for byte its own canonical form (a stored binding)."""
    value = decode(data)
    if canonical_dumps(value) != bytes(data):
        raise CodecError("not_canonical", "bytes differ from canonical JSON")
    return value


# ---------------------------------------------------------------------------------------------
# field schemas


@dataclass(frozen=True)
class Field:
    """One field's type: `check` returns the value or raises `CodecError`."""

    name: str
    check: Callable[[Any], Any]


def _int_field(minimum: int) -> Callable[[Any], int]:
    def check(value: Any) -> int:
        # bool is an int subclass, and a float or string is never a number here
        if isinstance(value, bool) or not isinstance(value, int):
            raise CodecError("not_integer", repr(value))
        if value < minimum or value >= INT_LIMIT:
            raise CodecError("number_out_of_range", repr(value))
        return value

    return check


def _str_field(value: Any) -> str:
    if not isinstance(value, str):
        raise CodecError("not_string", repr(value))
    return value


def _any_field(value: Any) -> Any:
    return value


UINT = Field("uint", _int_field(0))  # positions, offsets, counts: 0 means none
POS = Field("pos", _int_field(1))  # epoch, seq, generation, link number, attempt
STR = Field("str", _str_field)
ANY = Field("any", _any_field)  # opaque here; judged by its own rule (P.9) later


def nullable(inner: Field) -> Field:
    """A field that may also be `null` (an unbound worker's hello: catalogue id and generation)."""

    def check(value: Any) -> Any:
        return None if value is None else inner.check(value)

    return Field(f"nullable_{inner.name}", check)


def decode_object(data: Any, fields: Mapping[str, Field]) -> dict[str, Any]:
    """Decode (when bytes or text) then type one object against `fields`.

    Unknown fields and missing fields are refusals; every present field is checked by its type.
    """
    value = decode(data) if isinstance(data, (bytes, bytearray, memoryview, str)) else data
    if not isinstance(value, dict):
        raise CodecError("not_object", type(value).__name__)
    unknown = sorted(set(value) - set(fields))
    if unknown:
        raise CodecError("unknown_field", ",".join(unknown))
    missing = sorted(set(fields) - set(value))
    if missing:
        raise CodecError("missing_field", ",".join(missing))
    result: dict[str, Any] = {}
    for name, field in fields.items():
        try:
            result[name] = field.check(value[name])
        except CodecError as exc:
            raise CodecError(exc.reason, f"{name}: {exc.detail}") from None
    return result


def decode_arguments(
    data: bytes | bytearray | memoryview, fields: Mapping[str, Field] | None = None
) -> dict[str, Any]:
    """Decode canonical command arguments: an object, byte for byte canonical, the same refusals.

    With `fields` every argument is also typed and unknown or missing ones are refused.
    """
    value = decode_canonical(data)
    if not isinstance(value, dict):
        raise CodecError("not_object", type(value).__name__)
    return decode_object(value, fields) if fields is not None else value


def canonical_arguments(arguments: Mapping[str, Any]) -> bytes:
    """The canonical bytes a command binding stores for `arguments`."""
    if not isinstance(arguments, Mapping):
        raise CodecError("not_object", type(arguments).__name__)
    return canonical_dumps(dict(arguments))
