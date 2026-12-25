"""Task 048 (PRD H.6): the silent-prelude and no-index legacy shapes render the exact tail.

Split out of test_log_merge_bounded_reads.py (same nodes, same bodies) so that no one module takes a
large part of a gate shard. The fixtures and assertions they share are imported from there.
"""

from __future__ import annotations

import json

import pytest

from ralphd import collapse_index
from ralphd.cli import ui_server
from ralphd.cli.log_render import new_render_state, render_to_lines
from ralphd.log_merge import OUTPUT_FILENAME, merged_lines
from tests.component.hub.test_log_merge_bounded_reads import (
    _api_logs_text,
    _assert_silent_prelude_publishes_unknown_state_not_empty_state,
    _write_iteration_with_interleaved_ignored_suffix,
    _write_iteration_with_older_thinking_marker,
)


async def test_a_silent_prelude_publishes_unknown_state_at_both_setter_depths(tmp_path, monkeypatch):
    """The seventh scenario (task cure-01-03-2, cure-01-01-3): the silent flood BEFORE the streamed
    text, at both setter depths review's probe names."""
    silent_prelude_root = tmp_path / "recognized-nonrendering-silent-prelude"
    silent_prelude_root.mkdir()
    await _assert_silent_prelude_publishes_unknown_state_not_empty_state(
        silent_prelude_root, monkeypatch)

    # Extended again (task cure-01-01-3): review's own SECOND setter depth
    # for the same silent-prelude variant, `test_Q_silent_prelude_preserves_
    # full_render[new-setter-depth-*]` -- 1,700 rather than 1,000 padded
    # silent events before the streamed text -- so the property is pinned at
    # BOTH depths review's probe names, not merely the one the shipped suite
    # already had.
    silent_prelude_root_1700 = tmp_path / "recognized-nonrendering-silent-prelude-1700"
    silent_prelude_root_1700.mkdir()
    await _assert_silent_prelude_publishes_unknown_state_not_empty_state(
        silent_prelude_root_1700, monkeypatch, prelude_count=1700)


@pytest.mark.parametrize("hidden_setter", [False, True],
                         ids=["no-earlier-text-delta", "earlier-hidden-text-delta"])
@pytest.mark.parametrize("shape", ["older-thinking-marker", "interleaved",
                                   "interleaved-shifted"])
def test_cold_no_index_legacy_shapes_render_the_exact_full_tail_on_both_hub_surfaces(
        tmp_path, monkeypatch, shape, hidden_setter):
    """Task 014 (PRD C.3): the cold, NO-index read on the transcript
    shapes the indexed performance scenarios above measure
    (`_write_iteration_with_older_thinking_marker`, and
    `_write_iteration_with_interleaved_ignored_suffix` at both
    alignments, 100,000 older `ignored` events each) -- with neither
    `render_index.json` nor `collapse_index.json` present, before or
    after -- renders exactly the full renderer's last 200 lines through
    `ui_server.rendered_log_lines` on both surfaces: the dead-run on-disk
    fallback and the live branch proxied through the real engine
    `GET /logs` ASGI handler.

    This is a correctness control only, with no byte cap: without an
    index the hub cannot know a disclosed-unresolved collapse flag's
    right value without scanning back for it, and pays that scan. The
    `earlier-hidden-text-delta` variant is why no cheaper guess is
    allowed: one `text_delta` halfway through the older history (far
    outside any bounded read) sets `textSeen`, so every visible
    `message_end` text below it is an already-streamed replay the full
    renderer suppresses -- the same transcript without it must print
    that text. A guessed flag gets exactly one of the two variants
    wrong."""
    root = tmp_path / "registry" / "runs" / "probe"
    if shape == "older-thinking-marker":
        real_lines = [json.dumps({"type": "message_end", "message": {"content": [
            {"type": "text", "text": f"visible {i}"}]}}) for i in range(200)]
        _write_iteration_with_older_thinking_marker(root, 1, 100_000, real_lines)
    else:
        _write_iteration_with_interleaved_ignored_suffix(
            root, 1, 100_000,
            trailing_ignored=1 if shape == "interleaved-shifted" else 0)
    itdir = root / "iterations" / "0001"
    output = itdir / OUTPUT_FILENAME
    if hidden_setter:
        raw = output.read_text().splitlines()
        assert json.loads(raw[50_000])["type"] == "ignored"
        raw[50_000] = json.dumps({"type": "message_update", "assistantMessageEvent": {
            "type": "text_delta", "delta": "hidden earlier streamed text"}})
        output.write_text("\n".join(raw) + "\n")
    assert not (itdir / "render_index.json").exists()
    assert not (itdir / collapse_index.INDEX_FILENAME).exists()

    full = render_to_lines("".join(merged_lines(root)), tty=False,
                           state=new_render_state())
    expected = full[-200:]
    # The two variants genuinely differ, so this control can tell a
    # guessed flag from a resolved one.
    assert any("visible 199" in ln for ln in full) is (not hidden_setter)

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for live in (False, True):
        def _proxy(reg, run_id, url, **kw):
            if not live:
                return False, ""
            import asyncio
            import re
            n = int(re.search(r"tail=(\d+)", url).group(1))
            return True, asyncio.run(_api_logs_text(root, workspace, n))

        with monkeypatch.context() as m:
            m.setattr(ui_server, "_proxy_text", _proxy)
            hub_live, hub_lines = ui_server.rendered_log_lines(
                tmp_path / "registry", "probe", 200)
        assert hub_live == live, (shape, hidden_setter, live)
        assert hub_lines == expected, (shape, hidden_setter, live, hub_lines[-3:])
        assert not (itdir / "render_index.json").exists()
        assert not (itdir / collapse_index.INDEX_FILENAME).exists()
