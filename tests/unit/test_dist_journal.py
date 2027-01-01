"""The journal's lines (P.1.1, P.1.2): what `scan` takes for an entry, and what of a file is a torn tail.

The file cases on a real file, and the mark, are in `tests/component/distributed/test_journal_files.py`.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from ralphd.dist.store import journal
from ralphd.dist.store.journal import Statement
from tests.component.distributed.item_cpu import cpu_time  # noqa: F401

CATALOGUE = "0" * 32
JOURNAL = "1" * 32


def entries(count: int) -> list[bytes]:
    """The lines of a journal of `count` entries: `init`, then reservations."""
    previous, lines = None, []
    for position in range(1, count + 1):
        if position == 1:
            statements, facts = [], [journal.init_fact(JOURNAL, CATALOGUE)]
        else:
            statements = [Statement("INSERT INTO t VALUES (?, ?)", (position, b"\x00\n\xff"))]
            facts = [{"fact": "reserve", "run": f"run-{position}", "epoch": 1}]
        entry, line = journal.encode(position, previous, 1000 + position, statements, facts)
        previous = entry.digest
        lines.append(line)
    return lines


def sealed(body: dict) -> bytes:
    """A line with the digest its content has, whatever the content is: what no writer of ours makes."""
    def text(value: object) -> bytes:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()

    return text(body | {"digest": hashlib.sha256(text(body)).hexdigest()}) + b"\n"


def body_of(line: bytes) -> dict:
    return {key: value for key, value in json.loads(line).items() if key != "digest"}


def refused(lines: list[bytes], at: int, *, newer: bool = False) -> None:
    """The journal is refused at entry `at`, whatever the mark counts: nothing there is a torn tail."""
    reading = journal.scan(b"".join(lines))
    assert len(reading.entries) == at - 1
    assert reading.bad is not None and reading.bad.position == at
    assert reading.bad.newer is newer
    for committed in range(len(lines) + 1):
        assert not reading.torn_tail(committed)


def test_the_closed_list_of_facts_is_that_of_p_1_2():
    listed = (
        "init schema node reserve accept verdict outage outage_end command command_answer abort_intent"
        " abort_disposition hold hold_end hold_resolved restriction restriction_cleared gone_confirmed"
        " gone_refuted remove_node orphan orphan_stop orphan_gone"
    )
    assert journal.FACTS == tuple(listed.split())


def test_entries_are_read_back_as_they_were_written():
    lines = entries(3)
    reading = journal.scan(b"".join(lines))
    assert reading.bad is None and reading.end == len(b"".join(lines)) and not reading.torn_tail(0)
    first, second, third = reading.entries
    assert [entry.position for entry in reading.entries] == [1, 2, 3]
    assert [first.previous, second.previous, third.previous] == [None, first.digest, second.digest]
    assert first.facts == ({"fact": "init", "journal": JOURNAL, "catalogue": CATALOGUE, "version": 1},)
    assert second.clock == 1002
    assert second.statements == (Statement("INSERT INTO t VALUES (?, ?)", (2, b"\x00\n\xff")),)


def test_a_line_is_one_json_object_readable_without_this_program():
    for line in entries(2):
        assert line.count(b"\n") == 1 and line.endswith(b"\n")
        read = json.loads(line)
        assert set(read) == {"position", "previous", "digest", "format", "clock", "statements", "facts"}
        assert sealed(body_of(line)) == line


def test_a_statement_keeps_its_mark_and_every_kind_of_parameter():
    statement = Statement("UPDATE t SET a = ?", (None, "text", 0, 2**53 - 1, True, b""), counted=False)
    previous = journal.scan(entries(1)[0]).entries[0].digest
    _, line = journal.encode(2, previous, 5, [statement], [])
    assert journal.scan(entries(1)[0] + line).entries[1].statements == (statement,)


def test_a_tail_cut_at_each_byte_of_the_last_entry_is_torn_only_where_the_mark_does_not_count_it():
    first, second, last = entries(3)
    for cut in range(1, len(last)):
        reading = journal.scan(first + second + last[:cut])
        assert [entry.position for entry in reading.entries] == [1, 2], cut
        assert reading.end == len(first + second), cut
        assert reading.torn_tail(2), cut
        assert not reading.torn_tail(3), cut
    assert journal.scan(first + second).bad is None


def flipped(data: bytes, at: int) -> bytes:
    return data[:at] + bytes([data[at] ^ 1]) + data[at + 1 :]


@pytest.mark.parametrize("which", [0, 1], ids=["first", "middle"])
def test_a_flipped_byte_in_an_entry_with_one_after_it_is_never_a_torn_tail(which):
    lines = entries(3)
    for at in range(len(lines[which])):
        damaged = [flipped(line, at) if number == which else line for number, line in enumerate(lines)]
        reading = journal.scan(b"".join(damaged))
        assert len(reading.entries) == which, at
        assert reading.bad is not None and not reading.bad.newer, at
        # a mark stands at the last entry or one before it
        assert not reading.torn_tail(2) and not reading.torn_tail(3), at


def test_a_flipped_byte_in_the_last_entry_is_torn_only_where_the_mark_does_not_count_it():
    first, second, last = entries(3)
    for at in range(len(last)):
        reading = journal.scan(first + second + flipped(last, at))
        assert len(reading.entries) == 2, at
        assert reading.torn_tail(2), at
        assert not reading.torn_tail(3), at


@pytest.mark.parametrize("end", [b"", b"\n"], ids=["no-newline", "newline"])
def test_a_last_write_of_zeros_is_a_torn_tail(end):
    first, second, last = entries(3)
    reading = journal.scan(first + second + bytes(len(last) - len(end)) + end)
    assert len(reading.entries) == 2 and reading.torn_tail(2) and not reading.torn_tail(3)


@pytest.mark.parametrize("count", [3, 4], ids=["before-the-last", "in-the-middle"])
def test_a_missing_middle_line_breaks_the_chain_and_is_no_torn_tail(count):
    lines = entries(count)
    del lines[1]
    refused(lines, 2)


def test_rubbish_before_a_whole_line_is_no_torn_tail():
    first, second = entries(2)
    for committed in (0, 1, 2):
        assert not journal.scan(first + b"rubbish\n" + second).torn_tail(committed)


@pytest.mark.parametrize("where", [2, 3], ids=["middle", "last"])
def test_an_unknown_fact_makes_the_journal_a_newer_one(where):
    lines = entries(3)
    body = body_of(lines[where - 1])
    body["facts"] = [{"fact": "adopt", "epoch": 1}]
    lines[where - 1] = sealed(body)
    refused(lines[:where], where, newer=True)


@pytest.mark.parametrize("where", [1, 3], ids=["first", "last"])
def test_a_newer_format_is_seen_before_what_it_holds_is_judged(where):
    lines = entries(3)
    body = body_of(lines[where - 1]) | {"format": 2, "added": "later", "clock": "a time"}
    lines[where - 1] = sealed(body)
    refused(lines[:where], where, newer=True)


def test_a_newer_format_version_of_init_is_a_newer_journal():
    body = body_of(entries(1)[0])
    body["facts"][0] |= {"version": 2, "added": "later"}
    refused([sealed(body)], 1, newer=True)


NOT_POSITIVE = [True, "3", 0, -1, 1.5, None]


@pytest.mark.parametrize("value", NOT_POSITIVE)
def test_a_position_is_a_positive_integer(value):
    first, second = entries(2)
    refused_line = sealed(body_of(second) | {"position": value})
    reading = journal.scan(first + refused_line)
    assert len(reading.entries) == 1 and reading.bad is not None and reading.bad.position == 2
    # a negative or fractional number is none the codec reads: rubbish, like any other damaged line
    assert reading.torn_tail(1) is (value in (-1, 1.5))


# P.8.8: only the abort of a queued run, and the command that it is, are of no epoch
WITHOUT_AN_EPOCH = ("command", "command_answer", "abort_intent", "abort_disposition")
WITH_AN_EPOCH = [name for name in journal.FACTS if name != "init" and name not in WITHOUT_AN_EPOCH]


def no_entry(fact: dict) -> None:
    """No reader takes a second entry with this fact, whole as its line is, and no writer makes one."""
    first, second = entries(2)
    refused([first, sealed(body_of(second) | {"facts": [fact]})], 2)
    with pytest.raises(ValueError):
        journal.encode(2, journal.scan(first).entries[0].digest, 0, [], [fact])


def an_entry(fact: dict) -> None:
    first = entries(1)[0]
    _, line = journal.encode(2, journal.scan(first).entries[0].digest, 0, [], [fact])
    reading = journal.scan(first + line)
    assert reading.bad is None and reading.entries[1].facts == (fact,)


@pytest.mark.parametrize("name", [*WITH_AN_EPOCH, *WITHOUT_AN_EPOCH])
def test_an_epoch_is_a_positive_integer(name):
    rest = {"fact": name, "epoch": 1, "epochs": [1, 2]}
    an_entry(rest)
    for value in (True, False, "3", 0):
        no_entry(rest | {"epoch": value})
        no_entry(rest | {"epochs": [1, value]})


@pytest.mark.parametrize("value", [-1, 1.5])
@pytest.mark.parametrize("fact", [{"fact": "reserve"}, {"fact": "hold"}], ids=["epoch", "epochs"])
def test_an_epoch_that_is_no_number_of_the_codec_is_no_entry(fact, value):
    first, second = entries(2)
    fact = fact | {"epoch": value} if fact["fact"] == "reserve" else fact | {"epochs": [1, value]}
    reading = journal.scan(first + sealed(body_of(second) | {"facts": [fact]}))
    assert len(reading.entries) == 1 and reading.bad is not None and not reading.bad.newer
    with pytest.raises(ValueError):
        journal.encode(2, journal.scan(first).entries[0].digest, 0, [], [fact])


@pytest.mark.parametrize("name", WITH_AN_EPOCH)
def test_a_null_epoch_is_refused_in_a_fact_of_what_has_one(name):
    no_entry({"fact": name, "epoch": None, "epochs": [1]})


@pytest.mark.parametrize("name", WITHOUT_AN_EPOCH)
def test_a_null_epoch_says_that_the_run_was_queued(name):
    an_entry({"fact": name, "epoch": None})


@pytest.mark.parametrize("name", ["reserve", "verdict", "orphan"])
def test_a_reservation_a_verdict_and_an_orphan_name_their_epoch(name):
    an_entry({"fact": name, "epoch": 1})
    no_entry({"fact": name})


def test_a_hold_lists_its_epochs_and_the_list_holds_no_null():
    an_entry({"fact": "hold", "epochs": []})  # a hold without an assignment
    no_entry({"fact": "hold"})
    for epochs in ([None], None, 1):
        no_entry({"fact": "hold", "epochs": epochs})


@pytest.mark.parametrize(
    "change",
    [
        {"previous": "0" * 64},
        {"previous": None},
        {"position": 3},
        {"clock": "1"},
        {"clock": True},
        {"statements": {}},
        {"statements": [["sql"]]},
        {"statements": [{"sql": "x", "params": []}]},
        {"statements": [{"sql": "x", "params": [], "counted": 1}]},
        {"statements": [{"sql": "x", "params": [["a"]], "counted": True}]},
        {"statements": [{"sql": "x", "params": [{"bytes": "!"}], "counted": True}]},
        {"facts": {}},
        {"facts": ["reserve"]},
        {"facts": [{"epoch": 1}]},
        {"facts": [journal.init_fact(JOURNAL, CATALOGUE)]},
        {"more": 1},
    ],
    ids=lambda change: json.dumps(change)[:40],
)
def test_a_whole_line_with_a_wrong_content_is_refused_and_never_cut(change):
    first, second = entries(2)
    refused([first, sealed(body_of(second) | change)], 2)


@pytest.mark.parametrize("missing", ["clock", "facts", "previous", "statements"])
def test_a_whole_line_without_a_field_is_refused(missing):
    first, second = entries(2)
    body = body_of(second)
    del body[missing]
    refused([first, sealed(body)], 2)


@pytest.mark.parametrize(
    "facts",
    [
        [],
        [{"fact": "schema"}],
        [journal.init_fact(JOURNAL, CATALOGUE), {"fact": "schema"}],
        [{"fact": "init", "journal": JOURNAL, "version": 1}],
    ],
    ids=["none", "another", "init-and-more", "init-without-the-catalogue"],
)
def test_the_first_entry_is_init(facts):
    refused([sealed(body_of(entries(1)[0]) | {"facts": facts})], 1)


@pytest.mark.parametrize(
    "statements, facts",
    [
        ([], [{"fact": "adopt"}]),
        ([], [journal.init_fact(JOURNAL, CATALOGUE)]),
        ([Statement("x", (1.5,))], []),
        ([Statement("x", (-1,))], []),
        ([Statement("x", ({"bytes": "AA=="},))], []),
        ([Statement("x", ("\ud800",))], []),
    ],
    ids=["unknown-fact", "a-second-init", "float", "negative", "object", "lone-surrogate"],
)
def test_an_entry_no_reader_would_take_is_not_encoded(statements, facts):
    with pytest.raises(ValueError):
        journal.encode(2, "0" * 64, 0, statements, facts)
