"""The manifest a `hello` carries (PRD P.6): its three kinds of entry and its digest."""

from __future__ import annotations

import copy
import hashlib
from typing import Any

import pytest

from ralphd.dist.protocol import codec, frames, manifest, seam
from ralphd.dist.protocol.codec import CodecError

BINDING = {
    "run": "run-1", "epoch": 1, "assignment": "a-1", "kind": "note", "arguments": "{}",
    "principal": {"id": "local", "name": "local"},
}
COMMAND = {"command": "c-1", "state": "done", "binding": BINDING, "reply": {"answer": "ok", "result": 1, "source": "r"}}
ASSIGNMENT = {
    "entry": "assignment",
    "run": "run-1",
    "assignment": "a-1",
    "job": "job-1",
    "epoch": 1,
    "node": "node-a",
    "installation": "i-1",
    "catalogue": "cat-1",
    "generation": 4,
    "sha256": "0" * 64,
    "state": "finished",
    "completion": {"assignment": "a-1", "epoch": 1, "outcome": "failed", "evidence": "child", "final": 2},
    "launcher": {"state": "exited", "outcome": "failed", "evidence": "child", "mark": None},
    "lock": {"reading": "other", "holder": {"assignment": "a-2", "epoch": 2}},
    "buffered": {"first": 1, "last": 2},
    "commands": [COMMAND],
}
LOCK = {"entry": "lock", "run": "run-2", "lock": {"reading": "unidentified", "holder": None}}
ORPHAN = {
    "entry": "orphan_command",
    "run": "run-3",
    "assignment": "a-3",
    "command": {"command": "c-2", "state": "unreadable", "binding": None, "reply": None},
}


def hello(**override: Any) -> dict[str, Any]:
    fields = {
        "version": 2,
        "attempt": 3,
        "name": "node-a",
        "identity": "i-1",
        "catalogue": "cat-1",
        "generation": 7,
        "scan": "ok",
        "watermarks": [{"run": "run-1", "epoch": 1, "position": 0}],
        "evidence": [{"id": 1, "kind": "lock", "body": {"run": "run-2"}}],
        "entries": [ASSIGNMENT, LOCK, ORPHAN],
        "digest": "",
        **override,
    }
    fields["digest"] = override.get("digest", manifest.manifest_digest(fields))
    return fields


def test_the_digest_is_the_sha256_of_the_canonical_manifest() -> None:
    fields = hello()
    covered = {name: value for name, value in fields.items() if name != "digest"}
    assert fields["digest"] == hashlib.sha256(codec.canonical_dumps(covered)).hexdigest()


def test_the_digest_verifies_across_the_wire() -> None:
    frame = frames.decode_frame(frames.encode_frame("hello", **hello()), sender=frames.WORKER)
    assert manifest.digest_verifies(frame.fields)
    typed = manifest.decode_manifest(frame.fields)
    assert typed["entries"] == [ASSIGNMENT, LOCK, ORPHAN]


@pytest.mark.parametrize(
    "change",
    [
        {"attempt": 4},
        {"identity": "i-2"},
        {"catalogue": "cat-2"},
        {"generation": 8},
        {"scan": "failed"},
        {"watermarks": []},
        {"evidence": []},
        {"entries": [ASSIGNMENT, LOCK]},
        {"entries": [{**ASSIGNMENT, "sha256": "1" * 64}, LOCK, ORPHAN]},
    ],
)
def test_a_changed_header_or_entry_does_not_verify(change: dict[str, Any]) -> None:
    changed = {**hello(), **change}
    assert not manifest.digest_verifies(changed)
    with seam.disabled("manifest_digest_check"):
        assert manifest.digest_verifies(changed)


def _broken(entry: dict[str, Any], path: tuple[Any, ...], value: Any) -> dict[str, Any]:
    out = copy.deepcopy(entry)
    target: Any = out
    for step in path[:-1]:
        target = target[step]
    target[path[-1]] = value
    return out


@pytest.mark.parametrize(
    "entry",
    [
        _broken(ASSIGNMENT, ("entry",), "other"),
        _broken(ASSIGNMENT, ("extra",), 1),
        {name: value for name, value in ASSIGNMENT.items() if name != "sha256"},
        _broken(ASSIGNMENT, ("epoch",), 0),
        _broken(ASSIGNMENT, ("state",), "running"),
        _broken(ASSIGNMENT, ("state",), "live"),  # a tuple in a record that has none
        _broken(ASSIGNMENT, ("completion",), None),  # a finished record without its tuple
        _broken(ASSIGNMENT, ("buffered", "first"), 3),
        _broken(ASSIGNMENT, ("lock", "reading"), "free"),  # a holder of a free lock
        _broken(ASSIGNMENT, ("lock", "holder"), None),  # an identified engine nobody names
        _broken(ASSIGNMENT, ("commands", 0, "binding"), None),
        _broken(ASSIGNMENT, ("commands", 0, "reply"), None),
        _broken(ASSIGNMENT, ("commands", 0, "state"), "begin"),  # a reply before `done`
        _broken(ASSIGNMENT, ("commands", 0, "binding", "arguments"), "{ }"),
        _broken(LOCK, ("lock", "reading"), "free"),
        {**LOCK, "lock": {"reading": "own", "holder": {"assignment": "a-2", "epoch": 2}}},
        _broken(ORPHAN, ("command", "binding"), BINDING),
        "assignment",
    ],
)
def test_an_entry_that_does_not_fit_its_kind_is_refused(entry: Any) -> None:
    with pytest.raises(CodecError):
        manifest.decode_manifest(hello(entries=[entry]))


@pytest.mark.parametrize(
    "change",
    [
        {"scan": "partial"},
        {"watermarks": [{"run": "run-1", "epoch": 0, "position": 0}]},
        {"evidence": [{"id": 0, "kind": "lock", "body": None}]},
        {"evidence": [{"id": 1, "kind": "lock"}]},
    ],
)
def test_a_header_that_does_not_fit_is_refused(change: dict[str, Any]) -> None:
    with pytest.raises(CodecError):
        manifest.decode_manifest(hello(**change))


@pytest.mark.parametrize(
    "entries",
    [
        [LOCK, LOCK],
        [{**ASSIGNMENT, "commands": [COMMAND, COMMAND]}],
        [ASSIGNMENT, {**ASSIGNMENT, "state": "live", "completion": None}],  # one assignment, two states
        [ASSIGNMENT, {**ORPHAN, "command": COMMAND}],
        [ORPHAN, {**ORPHAN, "run": "run-4"}],
    ],
)
def test_a_byte_equal_repeat_is_refused_wherever_it_stands(entries: list[Any]) -> None:
    for ordered in (entries, entries[::-1]):
        with pytest.raises(CodecError, match="repeated_entry"):
            manifest.decode_manifest(hello(entries=ordered))


def test_a_command_entry_repeated_with_other_content_is_the_controllers_to_judge() -> None:
    other = {**COMMAND, "reply": {**COMMAND["reply"], "result": 2}}
    typed = manifest.decode_manifest(hello(entries=[{**ASSIGNMENT, "commands": [COMMAND, other]}]))
    assert typed["entries"][0]["commands"] == [COMMAND, other]
