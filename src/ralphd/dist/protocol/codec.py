"""Canonical JSON and the value codec (PRD P.3) [`codec_before_compare`].

Every frame and every stored or received command argument is decoded here before anything is
compared. The rules, in one place:

* Canonical JSON is sorted keys, no whitespace, UTF-8 (`canonical_dumps`), so equal values have
  equal bytes.
* A number is a JSON integer in [0, 2**53). A float form (`2.0`, `1e2`), a negative number, a
  value at or above 2**53, `NaN` and the infinities are refused wherever they appear.
* A duplicate object key, invalid UTF-8 (including a lone surrogate escape), a byte order mark and
  trailing content are refused.
* Nesting is never a refusal: arrays and objects may nest to any depth, when encoding and when
  decoding, so a judged field reaches its own rule whatever it holds and no answer depends on the
  interpreter's recursion limit. Every walk here is therefore iterative.
* A schema (`decode_object`) types each field: `UINT` (at least 0, `0` meaning none), `POS` (at
  least 1), `STR`, `ANY` (opaque, judged by its own rule later) or `nullable(...)`. A string, a
  boolean or `null` where a number is required is a refusal, as is an unknown or a missing field.

All refusals raise `CodecError`; its `reason` is a stable token.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

INT_LIMIT = 2**53  # numbers are integers in [0, INT_LIMIT)

_INT_TOKEN = re.compile(r"(0|[1-9][0-9]*)\Z")
_SPACE = re.compile(r"[ \t\n\r]*")
_NUMBER = re.compile(r"(-?(?:0|[1-9][0-9]*))(\.[0-9]+)?([eE][-+]?[0-9]+)?")
_LITERALS: tuple[tuple[str, Any], ...] = (("null", None), ("true", True), ("false", False))
_CONSTANTS = ("NaN", "Infinity", "-Infinity")
_STRING_MARK = re.compile(r'["\\]')
_STRUCTURE = re.compile(r'["\[\]{},]')
_STRING = json.JSONEncoder(ensure_ascii=False)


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


def _skip(text: str, at: int) -> int:
    match = _SPACE.match(text, at)
    return match.end() if match else at


def _syntax(expected: str, at: int) -> CodecError:
    return CodecError("invalid_json", f"expected {expected} at character {at}")


def _scan_string(text: str, at: int) -> tuple[str, int]:
    if text[at : at + 1] != '"':
        raise _syntax("a string", at)
    return json.decoder.scanstring(text, at + 1, True)  # type: ignore[attr-defined,no-any-return]


def _scan_key(text: str, at: int) -> tuple[str, int]:
    """An object key and its colon: the key and where its value starts."""
    key, at = _scan_string(text, at)
    at = _skip(text, at)
    if text[at : at + 1] != ":":
        raise _syntax("a colon", at)
    return key, _skip(text, at + 1)


def _scan_scalar(text: str, at: int) -> tuple[Any, int]:
    if text[at : at + 1] == '"':
        return _scan_string(text, at)
    for word, value in _LITERALS:
        if text.startswith(word, at):
            return value, at + len(word)
    for word in _CONSTANTS:
        if text.startswith(word, at):
            _parse_constant(word)
    match = _NUMBER.match(text, at)
    if match is None:
        raise _syntax("a value", at)
    if match.group(2) or match.group(3):
        _parse_float(match.group())
    return _parse_int(match.group()), match.end()


def _parse_deep(text: str) -> Any:
    """`json.loads` with the hooks of `decode`, without recursion: for what nests too deep for it."""
    # the open arrays (items, None) and objects (pairs, the key whose value comes next)
    stack: list[tuple[list[Any], str | None]] = []
    at = _skip(text, 0)
    while True:
        # a value starts at `at`
        value: Any
        opening = text[at : at + 1]
        if opening in ("[", "{"):
            at = _skip(text, at + 1)
            if text[at : at + 1] == ("]" if opening == "[" else "}"):
                value, at = [] if opening == "[" else {}, at + 1
            else:
                key = None
                if opening == "{":
                    key, at = _scan_key(text, at)
                stack.append(([], key))
                continue
        else:
            value, at = _scan_scalar(text, at)
        # a value ended at `at`: hand it to what encloses it, closing all that ends here
        while stack:
            at = _skip(text, at)
            items, key = stack.pop()
            items.append(value if key is None else (key, value))
            after = text[at : at + 1]
            if after == ",":
                at = _skip(text, at + 1)
                if key is not None:
                    key, at = _scan_key(text, at)
                stack.append((items, key))
                break
            if after != ("]" if key is None else "}"):
                raise _syntax("a comma or the end of the array or object", at)
            value, at = items if key is None else _pairs(items), at + 1
        else:
            if _skip(text, at) != len(text):
                raise _syntax("the end of the document", at)
            return value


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
        try:
            value = json.loads(
                text,
                object_pairs_hook=_pairs,
                parse_int=_parse_int,
                parse_float=_parse_float,
                parse_constant=_parse_constant,
            )
        except RecursionError:
            value = _parse_deep(text)
    except CodecError:
        raise
    except ValueError as exc:
        raise CodecError("invalid_json", str(exc)) from None
    _check_strings(value)
    return value


def _string_end(text: str, at: int) -> int:
    """Past the closing quote of the string opening at `at`, its content unjudged; the text's end if none closes it."""
    at += 1
    while (match := _STRING_MARK.search(text, at)) is not None:
        if match.group() == '"':
            return match.end()
        at = match.end() + 1  # the character after a backslash never closes the string
    return len(text)


def _member_texts(text: str, at: int, *, cut: bool = False) -> Iterator[str]:
    """The text of each member of the object whose content starts at `at`, found by its strings, brackets and
    commas alone. One that no comma or closing brace ends is cut short, and is left out unless `cut`."""
    start, depth = at, 0
    while (match := _STRUCTURE.search(text, at)) is not None:
        mark, at = match.group(), match.end()
        if mark == '"':
            at = _string_end(text, match.start())
        elif mark in "[{":
            depth += 1
        elif depth:
            if mark != ",":
                depth -= 1
        elif mark != "]":
            yield text[start : match.start()]
            if mark == "}":
                return
            start = at
    if cut:
        yield text[start:]


def _keyed_texts(text: str, at: int, *, cut: bool = False) -> Iterator[tuple[str, str]]:
    """`_member_texts`, each as its key and the text of its value; what cannot be read as a key names none."""
    for member in _member_texts(text, at, cut=cut):
        start = _skip(member, 0)
        if member[start : start + 1] != '"':
            continue
        try:
            key, start = _scan_key(member, start)
        except ValueError:
            continue
        yield key, member[start:]


def loose_members(text: str) -> Iterator[tuple[str, str]]:
    """The top-level members of a document that `decode` refuses, each key with the text of its value, a
    repeated one each time and one cut short too; none when the text opens no object. Nothing is judged: it
    is for a record of the refusal, never for acting on what the document asks."""
    at = _skip(text, 0)
    if text[at : at + 1] == "{":
        yield from _keyed_texts(text, at + 1, cut=True)


def peek_members(data: bytes | bytearray | memoryview | str, names: tuple[str, ...]) -> dict[str, int]:
    """The named top-level members of one JSON object, each a number of at least 1.

    For classification's envelope (P.3): only these members are judged. Whatever else the document holds,
    inside another member or after the object, is left unread for `decode` to refuse. A missing,
    repeated, cut short or ill-typed named member is a refusal, as is text that opens no object.
    """
    try:
        text = data if isinstance(data, str) else bytes(data).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CodecError("invalid_utf8", str(exc)) from None
    at = _skip(text, 0)
    if text[at : at + 1] != "{":
        raise CodecError("not_object", "not an object")
    found: dict[str, int] = {}
    for key, value in _keyed_texts(text, at + 1):
        if key in names:
            if key in found:
                raise CodecError("duplicate_key", key)
            found[key] = POS.check(_parse_int(value.rstrip(" \t\n\r")))
    missing = [name for name in names if name not in found]
    if missing:
        raise CodecError("missing_field", ",".join(missing))
    return found


# ---------------------------------------------------------------------------------------------
# encoding


def _scalar_text(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return _STRING.encode(value)
    if isinstance(value, int):
        if not 0 <= value < INT_LIMIT:
            raise CodecError("number_out_of_range", "integer outside [0, 2**53)")
        return int.__repr__(value)
    if isinstance(value, float):
        raise CodecError("number_not_integer", repr(value))
    raise CodecError("invalid_json", f"unsupported type {type(value).__name__}")


def _members(value: Any) -> tuple[str, str, Iterator[tuple[str, Any]]] | None:
    """A container's brackets and its members, each with the text before it; None for a scalar."""
    if isinstance(value, Mapping):
        for key in value:
            if not isinstance(key, str):
                raise CodecError("invalid_json", f"non-string key of type {type(key).__name__}")
        return "{", "}", ((_scalar_text(key) + ":", value[key]) for key in sorted(value))
    if isinstance(value, (list, tuple)):
        return "[", "]", (("", item) for item in value)
    return None


def canonical_dumps(value: Any) -> bytes:
    """Canonical JSON bytes: sorted keys, no whitespace, UTF-8; refuses what `decode` would."""
    parts: list[str] = []
    # the open containers: the container's id, its closing bracket, its members still to write
    stack: list[tuple[int, str, Iterator[tuple[str, Any]]]] = []
    enclosing: set[int] = set()
    item, prefix = value, ""
    while True:
        parts.append(prefix)
        opened = _members(item)
        if opened is None:
            parts.append(_scalar_text(item))
        else:
            if id(item) in enclosing:
                raise CodecError("invalid_json", "a value that contains itself")
            enclosing.add(id(item))
            parts.append(opened[0])
            stack.append((id(item), opened[1], opened[2]))
        first = opened is not None
        while stack:
            ident, closing, members = stack[-1]
            following = next(members, None)
            if following is not None:
                prefix, item = following
                if not first:
                    parts.append(",")
                break
            parts.append(closing)
            enclosing.discard(ident)
            stack.pop()
            first = False
        else:
            break
    try:
        return "".join(parts).encode("utf-8")
    except UnicodeEncodeError:
        raise CodecError("invalid_utf8", "lone surrogate") from None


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
            raise CodecError("not_integer", type(value).__name__)
        if value < minimum or value >= INT_LIMIT:
            raise CodecError("number_out_of_range", f"integer outside [{minimum}, 2**53)")
        return value

    return check


def _str_field(value: Any) -> str:
    if not isinstance(value, str):
        raise CodecError("not_string", type(value).__name__)
    return value


def _bool_field(value: Any) -> bool:
    if not isinstance(value, bool):
        raise CodecError("not_boolean", type(value).__name__)
    return value


def _any_field(value: Any) -> Any:
    return value


UINT = Field("uint", _int_field(0))  # positions, offsets, counts: 0 means none
POS = Field("pos", _int_field(1))  # epoch, seq, generation, link number, attempt
STR = Field("str", _str_field)
BOOL = Field("bool", _bool_field)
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
