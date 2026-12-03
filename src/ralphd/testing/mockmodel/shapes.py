"""The three wire shapes, as pure functions of an ``Answer``.

Each shape has ``<shape>_json`` (a whole, non-streamed reply) and ``<shape>_events`` (the
stream, as a list of ``(event_name, payload)``). The framing (SSE or the AWS event stream) is
the caller's.

- ``responses``: the OpenAI responses API (``POST /v1/responses``), what codex speaks.
- ``anthropic``: Anthropic messages (``POST /v1/messages``).
- ``bedrock``: the Bedrock runtime (``POST /model/<id>/converse[-stream]`` and
  ``/invoke[-with-response-stream]``), the shape of the Bedrock-compatible gateway.
"""
from __future__ import annotations

import base64
import binascii
import json
import struct

from .answers import Answer

SHAPES = ("responses", "anthropic", "bedrock")


def _usage(a: Answer) -> dict:
    u = a.usage
    return {"input": int(u["input_tokens"]), "output": int(u["output_tokens"]),
            "cache_read": int(u["cache_read_tokens"]),
            "cache_write": int(u["cache_write_tokens"])}


# -- OpenAI responses ---------------------------------------------------------

def _resp_usage(a: Answer) -> dict:
    u = _usage(a)
    return {"input_tokens": u["input"], "output_tokens": u["output"],
            "total_tokens": u["input"] + u["output"],
            "input_tokens_details": {"cached_tokens": u["cache_read"]},
            "output_tokens_details": {"reasoning_tokens": 0}}


def _resp_items(a: Answer, ids) -> list[dict]:
    items = [{"id": f"rs_{next(ids)}", "type": "reasoning", "summary":
              [{"type": "summary_text", "text": t} for t in a.thinking]}] if a.thinking else []
    items.append({"id": f"msg_{next(ids)}", "type": "message", "status": "completed",
                  "role": "assistant", "content": [
                      {"type": "output_text", "text": a.text, "annotations": []}]})
    return items


def responses_json(a: Answer, model: str, rid: str, ids) -> dict:
    return {"id": rid, "object": "response", "created_at": 0, "status": "completed",
            "model": model, "output": _resp_items(a, ids), "usage": _resp_usage(a),
            "error": None, "incomplete_details": None}


def responses_events(a: Answer, model: str, rid: str, ids) -> list[tuple[str, dict]]:
    base = {"id": rid, "object": "response", "created_at": 0, "model": model, "output": []}
    ev: list[tuple[str, dict]] = [
        ("response.created", {"type": "response.created",
                              "response": {**base, "status": "in_progress"}}),
        ("response.in_progress", {"type": "response.in_progress",
                                  "response": {**base, "status": "in_progress"}})]
    for idx, item in enumerate(_resp_items(a, ids)):
        stub = ({**item, "status": "in_progress", "content": []} if item["type"] == "message"
                else item)
        ev.append(("response.output_item.added", {"type": "response.output_item.added",
                                                  "output_index": idx, "item": stub}))
        if item["type"] == "message":
            part = {"type": "output_text", "text": "", "annotations": []}
            ev.append(("response.content_part.added", {
                "type": "response.content_part.added", "item_id": item["id"],
                "output_index": idx, "content_index": 0, "part": part}))
            # the text in two deltas, so a client sees a real stream
            half = max(1, len(a.text) // 2)
            for chunk in (a.text[:half], a.text[half:]):
                if chunk:
                    ev.append(("response.output_text.delta", {
                        "type": "response.output_text.delta", "item_id": item["id"],
                        "output_index": idx, "content_index": 0, "delta": chunk}))
            ev.append(("response.output_text.done", {
                "type": "response.output_text.done", "item_id": item["id"],
                "output_index": idx, "content_index": 0, "text": a.text}))
            ev.append(("response.content_part.done", {
                "type": "response.content_part.done", "item_id": item["id"],
                "output_index": idx, "content_index": 0, "part": item["content"][0]}))
        ev.append(("response.output_item.done", {"type": "response.output_item.done",
                                                 "output_index": idx, "item": item}))
    final = {**base, "status": "completed", "output": _resp_items_cached(ev),
             "usage": _resp_usage(a)}
    ev.append(("response.completed", {"type": "response.completed", "response": final}))
    for n, (_, p) in enumerate(ev):
        p["sequence_number"] = n
    return ev


def _resp_items_cached(events: list[tuple[str, dict]]) -> list[dict]:
    return [p["item"] for name, p in events if name == "response.output_item.done"]


# -- Anthropic messages -------------------------------------------------------

def _anth_usage(a: Answer) -> dict:
    u = _usage(a)
    return {"input_tokens": u["input"], "output_tokens": u["output"],
            "cache_read_input_tokens": u["cache_read"],
            "cache_creation_input_tokens": u["cache_write"]}


def _anth_blocks(a: Answer) -> list[dict]:
    blocks = [{"type": "thinking", "thinking": t, "signature": "mockmodel"}
              for t in a.thinking]
    blocks.append({"type": "text", "text": a.text})
    return blocks


def anthropic_json(a: Answer, model: str, mid: str) -> dict:
    return {"id": mid, "type": "message", "role": "assistant", "model": model,
            "content": _anth_blocks(a), "stop_reason": "end_turn", "stop_sequence": None,
            "usage": _anth_usage(a)}


def anthropic_events(a: Answer, model: str, mid: str) -> list[tuple[str, dict]]:
    usage = _anth_usage(a)
    start = {"id": mid, "type": "message", "role": "assistant", "model": model, "content": [],
             "stop_reason": None, "stop_sequence": None,
             "usage": {**usage, "output_tokens": 1}}
    ev: list[tuple[str, dict]] = [("message_start", {"type": "message_start",
                                                     "message": start})]
    for idx, block in enumerate(_anth_blocks(a)):
        if block["type"] == "thinking":
            ev.append(("content_block_start", {
                "type": "content_block_start", "index": idx,
                "content_block": {"type": "thinking", "thinking": "", "signature": ""}}))
            ev.append(("content_block_delta", {
                "type": "content_block_delta", "index": idx,
                "delta": {"type": "thinking_delta", "thinking": block["thinking"]}}))
            ev.append(("content_block_delta", {
                "type": "content_block_delta", "index": idx,
                "delta": {"type": "signature_delta", "signature": block["signature"]}}))
        else:
            ev.append(("content_block_start", {
                "type": "content_block_start", "index": idx,
                "content_block": {"type": "text", "text": ""}}))
            text = block["text"]
            half = max(1, len(text) // 2)
            for chunk in (text[:half], text[half:]):
                if chunk:
                    ev.append(("content_block_delta", {
                        "type": "content_block_delta", "index": idx,
                        "delta": {"type": "text_delta", "text": chunk}}))
        ev.append(("content_block_stop", {"type": "content_block_stop", "index": idx}))
    ev.append(("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": usage}))
    ev.append(("message_stop", {"type": "message_stop"}))
    return ev


# -- Bedrock runtime ----------------------------------------------------------

def bedrock_converse_json(a: Answer) -> dict:
    u = _usage(a)
    content = [{"reasoningContent": {"reasoningText": {"text": t, "signature": "mockmodel"}}}
               for t in a.thinking]
    content.append({"text": a.text})
    return {"output": {"message": {"role": "assistant", "content": content}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": u["input"], "outputTokens": u["output"],
                      "totalTokens": u["input"] + u["output"],
                      "cacheReadInputTokens": u["cache_read"],
                      "cacheWriteInputTokens": u["cache_write"]},
            "metrics": {"latencyMs": 1}}


def bedrock_converse_events(a: Answer) -> list[tuple[str, dict]]:
    u = _usage(a)
    ev: list[tuple[str, dict]] = [("messageStart", {"role": "assistant"})]
    idx = 0
    for t in a.thinking:
        ev.append(("contentBlockDelta", {"contentBlockIndex": idx, "delta": {
            "reasoningContent": {"text": t}}}))
        ev.append(("contentBlockDelta", {"contentBlockIndex": idx, "delta": {
            "reasoningContent": {"signature": "mockmodel"}}}))
        ev.append(("contentBlockStop", {"contentBlockIndex": idx}))
        idx += 1
    half = max(1, len(a.text) // 2)
    for chunk in (a.text[:half], a.text[half:]):
        if chunk:
            ev.append(("contentBlockDelta", {"contentBlockIndex": idx,
                                             "delta": {"text": chunk}}))
    ev.append(("contentBlockStop", {"contentBlockIndex": idx}))
    ev.append(("messageStop", {"stopReason": "end_turn"}))
    ev.append(("metadata", {
        "usage": {"inputTokens": u["input"], "outputTokens": u["output"],
                  "totalTokens": u["input"] + u["output"],
                  "cacheReadInputTokens": u["cache_read"],
                  "cacheWriteInputTokens": u["cache_write"]},
        "metrics": {"latencyMs": 1}}))
    return ev


def bedrock_invoke_chunks(a: Answer, model: str, mid: str) -> list[tuple[str, dict]]:
    """``invoke-with-response-stream``: each Anthropic event rides in a ``chunk`` event."""
    return [("chunk", {"bytes": base64.b64encode(json.dumps(p).encode()).decode()})
            for _, p in anthropic_events(a, model, mid)]


# -- framing ------------------------------------------------------------------

def sse(events: list[tuple[str, dict]], with_event_line: bool = True) -> list[bytes]:
    out = []
    for name, payload in events:
        head = f"event: {name}\n" if with_event_line else ""
        out.append(f"{head}data: {json.dumps(payload)}\n\n".encode())
    return out


def _header(name: str, value: str) -> bytes:
    n, v = name.encode(), value.encode()
    return bytes([len(n)]) + n + b"\x07" + struct.pack(">H", len(v)) + v


def eventstream_frame(event_type: str, payload: dict) -> bytes:
    """One AWS event-stream message (prelude, headers, payload, CRC32s)."""
    headers = (_header(":event-type", event_type) + _header(":content-type", "application/json")
               + _header(":message-type", "event"))
    body = json.dumps(payload).encode()
    total = 12 + len(headers) + len(body) + 4
    prelude = struct.pack(">II", total, len(headers))
    prelude += struct.pack(">I", binascii.crc32(prelude) & 0xFFFFFFFF)
    msg = prelude + headers + body
    return msg + struct.pack(">I", binascii.crc32(msg) & 0xFFFFFFFF)


def eventstream(events: list[tuple[str, dict]]) -> list[bytes]:
    return [eventstream_frame(name, payload) for name, payload in events]


def decode_eventstream(raw: bytes) -> list[tuple[str, dict]]:
    """The inverse of ``eventstream``: ``(event type, payload)`` per frame. Raises
    ``ValueError`` on a bad length, prelude CRC or message CRC, so a test that decodes a reply
    has checked its framing."""
    out, pos = [], 0
    while pos < len(raw):
        total, hlen = struct.unpack(">II", raw[pos:pos + 8])
        if raw[pos:pos + total].__len__() != total:
            raise ValueError("truncated frame")
        if struct.unpack(">I", raw[pos + 8:pos + 12])[0] != binascii.crc32(raw[pos:pos + 8]):
            raise ValueError("bad prelude crc")
        if struct.unpack(">I", raw[pos + total - 4:pos + total])[0] != binascii.crc32(
                raw[pos:pos + total - 4]):
            raise ValueError("bad message crc")
        headers, hpos = {}, pos + 12
        while hpos < pos + 12 + hlen:
            nlen = raw[hpos]
            name = raw[hpos + 1:hpos + 1 + nlen].decode()
            vlen = struct.unpack(">H", raw[hpos + 2 + nlen:hpos + 4 + nlen])[0]
            headers[name] = raw[hpos + 4 + nlen:hpos + 4 + nlen + vlen].decode()
            hpos += 4 + nlen + vlen
        payload = raw[pos + 12 + hlen:pos + total - 4]
        out.append((headers[":event-type"], json.loads(payload)))
        pos += total
    return out
