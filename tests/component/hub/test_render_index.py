"""Task 012 (PRD v0.26 requirement C.1, #271): `ralphd.render_index`, the
engine-owned side index maintained INCREMENTALLY while an iteration runs,
never only at its end.

v0.25's `collapse_index.json` (task 020/021) is written exactly once, from
`engine/loop.py`'s own iteration-boundary bookkeeping, after the runner has
already returned and `output.jsonl` is fully written -- the case an
operator actually watches, a LIVE iteration, always has no index at all.
PRD C.1's ruling: the side index may record whatever a bounded tail needs
(rendered-line byte offsets, the renderer's own state at those offsets)
beside the collapse segments, and it may be written incrementally.

Two properties, one test class each:

* the engine's own live write path -- `engine/runner.py`'s `pump()`, the
  ONE place `output.jsonl` is written while an iteration is still running
  -- extends `render_index.json` as it goes, not only once the transcript
  is finished; a reader that opens it mid-iteration finds a file that
  validates against the bytes actually on disk right then --
  `TestWrittenWhileLive`;
* every checkpoint the index ever records, on both PRD Q's own canonical
  fixture and the silent-prelude variant, equals what an independent full
  `log_render` render of the transcript's prefix up to that same byte
  produces -- `TestEntriesEqualAFullRenderOfTheirOwnPrefix`.

Mutation case (recorded in the commit message): removing `runner.py`'s
`live_index.feed`/`flush` calls from `pump()` (leaving only `loop.py`'s
end-of-iteration `render_index.write_index` call) makes
`test_the_index_exists_and_validates_before_the_iteration_ends` fail --
this pins the fact this task's own criterion 3 exists to fail at `9b72b700`
(no `render_index` module existed there at all).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import signal
import zlib

import pytest

from ralphd import render_index
from ralphd.cli import ui_server
from ralphd.cli.log_render import new_render_state, render_to_lines
from ralphd.engine import runner as runner_mod
from ralphd.engine.runner import PiRunner
from ralphd.log_merge import OUTPUT_FILENAME, merged_lines
from tests.component.hub.test_log_merge_bounded_reads import (
    _count_transcript_bytes,
    _write_iteration_with_recognized_nonrendering_gap,
)


def _independent_checkpoints(raw: bytes) -> list[dict]:
    """A from-scratch, single forward pass over `raw` using ONLY
    `log_render`'s own public primitives (`new_render_state`,
    `render_to_lines`) -- never `render_index.LiveRenderIndex` -- so
    comparing its output against a written index proves that index's own
    checkpoints really do describe a full render of every prefix they
    claim to cover, not merely that `render_index.py` agrees with itself.
    Each entry's `lineCrc32` is `zlib.crc32` of that one raw line's own
    bytes, computed here directly off the transcript."""
    state = new_render_state()
    rendered_lines = 0
    offset = 0
    out = []
    for raw_line in raw.splitlines(keepends=True):
        text = raw_line.decode("utf-8", errors="replace")
        produced = render_to_lines(text, tty=False, state=state)
        rendered_lines += len(produced)
        offset += len(raw_line)
        out.append({"byteOffset": offset, "renderedLines": rendered_lines,
                    "state": render_index._state_to_json(state),
                    "lineCrc32": zlib.crc32(raw_line)})
    return out


class TestEntriesEqualAFullRenderOfTheirOwnPrefix:
    """Success criterion 4: on PRD Q's own canonical fixture (`gap_count=
    1,000`, no prelude) and the silent-prelude variant (`gap_count=
    10,000`, `prelude_count=1,000`), at EVERY recorded offset the index's
    own entry equals what a full `log_render` render of the transcript's
    prefix up to that offset produces."""

    @pytest.mark.parametrize("gap_count,prelude_count,label", [
        (1_000, 0, "prd-q-canonical"),
        (10_000, 1_000, "silent-prelude"),
    ])
    def test_every_checkpoint_matches_an_independent_full_render(
            self, tmp_path, gap_count, prelude_count, label):
        run_root = tmp_path / label / "registry" / "runs" / "probe"
        gap = json.dumps({"type": "message_end", "message": {"content": []},
                          "padding": "x" * 1000})
        _write_iteration_with_recognized_nonrendering_gap(
            run_root, 1, "streamed text", gap, gap_count,
            prelude_count=prelude_count)
        itdir = run_root / "iterations" / "0001"
        output_path = itdir / OUTPUT_FILENAME

        index = render_index.compute_render_index(output_path)
        expected = _independent_checkpoints(output_path.read_bytes())

        assert index["transcriptBytes"] == output_path.stat().st_size
        assert len(index["checkpoints"]) == len(expected) > 0
        assert index["checkpoints"] == expected, label

    def test_write_index_persists_the_same_checkpoints_computed_in_memory(
            self, tmp_path):
        """`write_index` (the engine's iteration-boundary call) is not a
        second, drifting implementation of `compute_render_index` -- it
        writes exactly that function's own return value, byte for byte."""
        run_root = tmp_path / "registry" / "runs" / "probe"
        gap = json.dumps({"type": "message_end", "message": {"content": []}})
        _write_iteration_with_recognized_nonrendering_gap(
            run_root, 1, "hi", gap, 50)
        itdir = run_root / "iterations" / "0001"
        # `write_index` first: it provenance-stamps the transcript's mtime
        # (task cure-01-01-4), so a rebuild computed AFTER it sees the very
        # witness it published.
        render_index.write_index(itdir)
        in_memory = render_index.compute_render_index(itdir / OUTPUT_FILENAME)
        on_disk = json.loads((itdir / render_index.INDEX_FILENAME).read_text())
        assert on_disk == render_index.encode_index(in_memory)
        assert render_index.decode_index(on_disk) == in_memory


class TestCompactOnDiskEncoding:
    """Task 013 (v0.27 D.1, #275): `render_index.json` stores each distinct
    render state once and the checkpoints as parallel integer columns
    (`encode_index`/`decode_index`, version 5); the in-memory shape every
    reader uses is unchanged, and anything that is not a well-formed
    version-5 document is refused."""

    def _indexed(self, tmp_path, gap_count=200):
        run_root = tmp_path / "registry" / "runs" / "probe"
        gap = json.dumps({"type": "message_end", "message": {"content": []}})
        _write_iteration_with_recognized_nonrendering_gap(
            run_root, 1, "hi", gap, gap_count)
        itdir = run_root / "iterations" / "0001"
        render_index.write_index(itdir)
        return itdir

    def test_each_distinct_state_is_stored_once_and_decodes_exactly(self, tmp_path):
        itdir = self._indexed(tmp_path)
        doc = json.loads((itdir / render_index.INDEX_FILENAME).read_text())
        in_memory = render_index.compute_render_index(itdir / OUTPUT_FILENAME)
        distinct = {json.dumps(cp["state"], sort_keys=True)
                    for cp in in_memory["checkpoints"]}
        assert doc["version"] == render_index.INDEX_VERSION == 5
        assert len(doc["states"]) == len(distinct) < len(in_memory["checkpoints"])
        assert all(len(doc["checkpoints"][k]) == len(in_memory["checkpoints"])
                   for k in render_index._COLUMN_KEYS)
        loaded = render_index.load_index(itdir)
        assert loaded is not None
        assert loaded["checkpoints"] == in_memory["checkpoints"]

    def test_the_0_26_dense_version_4_document_is_refused(self, tmp_path):
        itdir = self._indexed(tmp_path)
        dense = render_index.decode_index(
            json.loads((itdir / render_index.INDEX_FILENAME).read_text()))
        dense["version"] = 4
        (itdir / render_index.INDEX_FILENAME).write_text(json.dumps(dense))
        assert render_index.load_index(itdir) is None

    @pytest.mark.parametrize("damage", [
        "short-column", "state-id-out-of-range", "negative-state-id",
        "bool-delta", "string-delta", "zero-offset-delta",
        "negative-lines-delta", "states-not-a-list", "columns-not-an-object"])
    def test_a_malformed_compact_document_is_refused(self, tmp_path, damage):
        itdir = self._indexed(tmp_path)
        path = itdir / render_index.INDEX_FILENAME
        assert render_index.load_index(itdir) is not None
        doc = json.loads(path.read_text())
        cols = doc["checkpoints"]
        if damage == "short-column":
            cols["lineCrc32"].pop()
        elif damage == "state-id-out-of-range":
            cols["stateIds"][-1] = len(doc["states"])
        elif damage == "negative-state-id":
            cols["stateIds"][-1] = -1
        elif damage == "bool-delta":
            cols["byteOffsetDeltas"][3] = True
        elif damage == "string-delta":
            cols["renderedLinesDeltas"][3] = "0"
        elif damage == "zero-offset-delta":
            cols["byteOffsetDeltas"][3] = 0
        elif damage == "negative-lines-delta":
            cols["renderedLinesDeltas"][3] = -1
        elif damage == "states-not-a-list":
            doc["states"] = {"0": doc["states"][0]}
        else:
            doc["checkpoints"] = render_index.decode_index(doc)["checkpoints"]
        path.write_text(json.dumps(doc))
        assert render_index.load_index(itdir) is None, damage


class _FedStdout(asyncio.StreamReader):
    """The fake child's stdout: the test feeds it lines, and `hungry` is set
    each time the runner's pump has read every line fed so far and asks for
    the next one -- the moment everything fed is on disk and in the index's
    writer, an event and not a clock reading."""

    def __init__(self):
        super().__init__(limit=runner_mod.STREAM_LIMIT)
        self.hungry = asyncio.Event()
        self._fed = 0
        self._read = 0

    def feed_lines(self, events) -> None:
        self.hungry.clear()
        for event in events:
            self._fed += 1
            self.feed_data(json.dumps(event).encode() + b"\n")

    async def readline(self) -> bytes:
        if self._read == self._fed and not self.at_eof():
            self.hungry.set()
        line = await super().readline()
        if line:
            self._read += 1
        return line


class _FakePi:
    """In-process stand-in for the `pi` child `PiRunner.run` spawns: enough of
    `asyncio.subprocess.Process` for `_run_child`. The test streams its stdout
    (`stdout.feed_lines`); it never exits by itself while the test holds it,
    so the iteration is genuinely still running when the test looks, until
    `exit()` or a signal from the runner's kill helper ends it."""

    pid = 4_100_000

    def __init__(self):
        self.returncode: int | None = None
        self.stdin = self
        self.stdout = _FedStdout()
        self._exited = asyncio.Event()

    def write(self, data: bytes) -> None:
        pass

    def write_eof(self) -> None:
        pass

    def exit(self, code: int) -> None:
        if self.returncode is None:
            self.returncode = code
            self.stdout.feed_eof()
            self._exited.set()

    def kill(self) -> None:
        self.exit(-signal.SIGKILL)

    async def wait(self) -> int:
        await self._exited.wait()
        return self.returncode


def _runner_over_a_fake_pi(tmp_path, monkeypatch, workspace):
    """A `PiRunner` whose spawn is answered by a fresh `_FakePi` (`children`
    lists each one) and whose kill helper signals that child: no OS process,
    no OS signal and no clock."""
    children: list[_FakePi] = []

    async def spawn(*cmd, **_kw):
        children.append(_FakePi())
        return children[-1]

    def kill_child(pid, sig):
        for child in children:
            if child.pid == pid and child.returncode is None:
                child.exit(-sig)
                return
        raise ProcessLookupError(pid)

    monkeypatch.setattr(runner_mod.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(runner_mod, "_kill_child", kill_child)
    return PiRunner(workspace=workspace, pi_bin=str(tmp_path / "fake-pi")), children


_DELTA = {"type": "message_update",
          "assistantMessageEvent": {"type": "text_delta", "delta": "x"}}


def _run_and_peek_mid_flight(tmp_path, monkeypatch, itdir, transcript, n):
    """Start `PiRunner.run` against a fake pi that streams `n` distinct,
    recognized NDJSON events -- comfortably more than
    `render_index.LIVE_FLUSH_EVERY_LINES` -- and then stays running, never
    closing its stdout: an iteration that is genuinely still RUNNING when a
    reader looks at its render index. Once the pump has taken every line,
    read `render_index.load_index(itdir)`, then cancel the still-running
    call and let `PiRunner.run`'s own `finally` kill the child. Returns the
    index read while `PiRunner.run` had NOT yet returned -- genuinely
    mid-iteration, never a post-hoc rebuild after the fact."""
    runner, children = _runner_over_a_fake_pi(tmp_path, monkeypatch, tmp_path)

    async def go():
        task = asyncio.ensure_future(
            runner.run("prompt", transcript, timeout_s=60))
        while not children:
            await asyncio.sleep(0)
        child = children[0]
        child.stdout.feed_lines([_DELTA] * n)
        await child.stdout.hungry.wait()
        seen = render_index.load_index(itdir)
        assert not task.done(), "the runner call must still be mid-flight"
        task.cancel()
        with contextlib.suppress(BaseException):
            await task
        assert child.returncode == -signal.SIGKILL, "the runner's finally kills the child"
        return seen

    return asyncio.run(go())


class TestWrittenWhileLive:
    """Success criteria 1-3: the render index is extended by the engine's
    own live write path while `output.jsonl` is still being written, and a
    reader mid-iteration finds a file that validates against exactly the
    bytes on disk right then -- never only a post-hoc rebuild once the
    iteration (and the whole transcript) is already finished."""

    def test_the_index_exists_and_validates_before_the_iteration_ends(
            self, tmp_path, monkeypatch):
        n = render_index.LIVE_FLUSH_EVERY_LINES + 10
        itdir = tmp_path / "iterations" / "0001"
        itdir.mkdir(parents=True)
        transcript = itdir / OUTPUT_FILENAME

        index = _run_and_peek_mid_flight(
            tmp_path, monkeypatch, itdir, transcript, n)

        assert index is not None, "the live-written index must validate"
        actual_size = transcript.stat().st_size
        assert actual_size > 0
        # It was written WHILE running, not only by some final rebuild
        # after the fact: it covers strictly fewer bytes than the whole
        # transcript's own `n` lines (the last partial batch under
        # `LIVE_FLUSH_EVERY_LINES` is still on disk, just not yet flushed
        # into the index) -- proof the periodic in-`pump()` flush, never
        # `loop.py`'s end-of-iteration call (never reached here -- this
        # runner call is `PiRunner.run` in isolation, cancelled before it
        # ever returns), is what produced it.
        assert 0 < index["transcriptBytes"] < actual_size

        # And what it DOES cover really does equal a full render of that
        # exact prefix.
        covered = transcript.read_bytes()[: index["transcriptBytes"]]
        assert index["checkpoints"] == _independent_checkpoints(covered)

    def test_the_uncovered_suffix_is_unindexed_not_invalid(self, tmp_path, monkeypatch):
        """PRD C.1's own reader contract: a transcript that has grown past
        what the index covers does not make the index INVALID -- it stays
        a validated index for a shorter prefix, and the difference between
        `transcriptBytes` and the transcript's actual current size is
        exactly the suffix a bounded reader must treat as unindexed."""
        n = render_index.LIVE_FLUSH_EVERY_LINES + 5
        itdir = tmp_path / "iterations" / "0001"
        itdir.mkdir(parents=True)
        transcript = itdir / OUTPUT_FILENAME

        index = _run_and_peek_mid_flight(
            tmp_path, monkeypatch, itdir, transcript, n)

        assert index is not None
        actual_size = transcript.stat().st_size
        uncovered = actual_size - index["transcriptBytes"]
        assert uncovered > 0
        # An index that claimed MORE than the transcript's current size
        # would instead be refused outright (the one real disagreement --
        # a truncated/rewritten transcript, `collapse_index.load_index`'s
        # own equivalent case).
        doc = dict(index)
        doc["transcriptBytes"] = actual_size + 1
        (itdir / render_index.INDEX_FILENAME).write_text(
            json.dumps(render_index.encode_index(doc)))
        assert render_index.load_index(itdir) is None


def _said(text):
    return {"type": "message_end", "message": {"content": [
        {"type": "text", "text": text}]}}


_TOOL_CALL = {
    "before": _said("before"),
    "start": {"type": "tool_execution_start", "toolCallId": "call-1",
              "toolName": "bash", "args": {"command": "sleep 1"}},
    "pad": {"type": "message_end", "message": {"content": []},
            "padding": "x" * 1000},
    "during": _said("during"),
    "end": {"type": "tool_execution_end", "toolCallId": "call-1",
            "toolName": "bash", "isError": False,
            "result": {"content": [{"type": "text", "text": "ok"}]}},
    "after": _said("after"),
}


class TestPendingToolCallAcrossFlushes:
    """A live index stays valid across every flush made while a tool call
    is pending: `tool_pending` holds a `(name, args)` pair, and the flush's
    own self-check of what it last published must compare that state in
    the same (JSON) shape it was stored in, or the writer poisons itself
    and every live tail falls back to reading the whole transcript."""

    PAD = 1500

    def test_index_stays_valid_and_the_hub_tail_bounded(self, tmp_path,
                                                         monkeypatch):
        reg = tmp_path / "registry"
        run_root = reg / "runs" / "probe"
        itdir = run_root / "iterations" / "0001"
        itdir.mkdir(parents=True)
        (itdir / "meta.json").write_text(json.dumps({
            "number": 1, "phase": "worker", "model": "stub-model",
            "approach": 1, "startedAt": "2025-01-01T00:00:00Z",
            "exitCode": None, "error": None, "usage": {"totalTokens": 1}}))
        transcript = itdir / OUTPUT_FILENAME
        (tmp_path / "workspace").mkdir()
        runner, children = _runner_over_a_fake_pi(
            tmp_path, monkeypatch, tmp_path / "workspace")
        # The dead-run on-disk surface; both surfaces try the same
        # `render_index.bounded_tail` first.
        monkeypatch.setattr(ui_server, "_proxy_text",
                            lambda *a, **kw: (False, ""))

        def tail_two():
            full = render_to_lines("".join(merged_lines(run_root)),
                                   tty=False, state=new_render_state())
            with monkeypatch.context() as mp:
                counts = _count_transcript_bytes(mp)
                _, rendered = ui_server.rendered_log_lines(reg, "probe", 2)
            return counts[0], rendered, full[-2:]

        def assert_index_valid():
            index = render_index.load_index(itdir)
            assert index is not None, "the live index must validate"
            assert index["poisoned"] is False
            return index

        async def go_run():
            task = asyncio.ensure_future(
                runner.run("prompt", transcript, timeout_s=120))
            while not children:
                await asyncio.sleep(0)
            pi = children[0]
            # A tool call starts, `PAD` silent ~1 KB lines stream while it is
            # still pending -- many live flushes, and well over a megabyte of
            # transcript -- and the fake pi says 'during'.
            pi.stdout.feed_lines([_TOOL_CALL["before"], _TOOL_CALL["start"],
                                  *[_TOOL_CALL["pad"]] * self.PAD,
                                  _TOOL_CALL["during"]])
            await pi.stdout.hungry.wait()
            assert not task.done(), "the fake pi ended early"
            assert b"during" in transcript.read_bytes()[-200:]
            # Mid-iteration, the tool call still pending: the writer has
            # flushed many times since `tool_execution_start`.
            mid = assert_index_valid()
            assert mid["checkpoints"][-1]["state"]["tool_pending"] == {
                "call-1": ["bash", {"command": "sleep 1"}]}
            size = transcript.stat().st_size
            assert size > 1_000_000
            mid_tail = tail_two()
            # Then the call ends, the fake pi says 'after' and exits.
            pi.stdout.feed_lines([_TOOL_CALL["end"], _TOOL_CALL["after"]])
            pi.exit(0)
            await task
            return mid_tail, size

        (mid_bytes, mid_rendered, mid_full), mid_size = asyncio.run(go_run())
        assert mid_rendered == mid_full
        assert mid_full[-1].endswith("during")
        assert mid_bytes < 1_000_000, (mid_bytes, mid_size)

        final = assert_index_valid()
        assert final["transcriptBytes"] == transcript.stat().st_size
        end_bytes, end_rendered, end_full = tail_two()
        assert end_rendered == end_full
        assert end_full[-1].endswith("after")
        assert end_bytes < 1_000_000, end_bytes
