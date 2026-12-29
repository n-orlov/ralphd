"""``logs --follow`` (PRD G.1, F.1): what it writes is the log's bytes, across a controller restart and cuts.

The first case runs the controller, node-a's worker and launcher and a fake engine as processes, and the
client as one of its own, over a context whose URL is a TCP tap in front of the API. The others ask a
server of the test for the endings and the streams a controller seldom sends.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.client import cli, failure, follow
from ralphd.testing.distfake.engine import read_oracle
from tests.component.distributed.test_dist_client_pull import Scripted, Tap, environment, head
from tests.component.distributed.test_dist_history_follow import logs_of
from tests.component.distributed.test_dist_stream_restarts import EVENTS, ITERATIONS, LOG_BYTES, deployed
from tests.component.distributed.test_dist_stream_viewers import REPOSITORY
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

CLIENT = [sys.executable, "-m", "ralphd.dist.client"]


@contextlib.contextmanager
def following(env: dict[str, str], directory: Path, *argv: str):
    """A client process that writes what it follows into ``out`` and ``err`` of `directory`."""
    with open(directory / "out", "wb") as out, open(directory / "err", "wb") as err:
        process = subprocess.Popen(
            [*CLIENT, *argv], cwd=REPOSITORY, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err
        )
        try:
            yield process
        finally:
            process.kill()
            process.wait(wait_bound())


async def followed(directory: Path) -> None:
    async with deployed() as one, Tap(lambda: one.api) as tap:
        token_file = directory / "token"
        token_file.write_text(one.bearer, encoding="ascii")
        token_file.chmod(0o600)
        env = {"HOME": str(directory), "PATH": "/usr/bin:/bin"}
        assert cli.main(["context", "add", "c", "--url", tap.url, "--token-file", str(token_file)], env) == 0
        assert cli.main(["context", "use", "c"], env) == 0
        processes, allowed = one.processes, 0

        def written() -> bytes:
            return (directory / "out").read_bytes()

        async def goes_on(more: int) -> None:
            """The engine emits `more` events, and the client gets the log that goes with them."""
            nonlocal allowed
            allowed += more
            processes.allow(allowed)
            share = allowed * ITERATIONS * LOG_BYTES // EVENTS - 25_000

            def look():
                assert client.poll() is None, (directory / "err").read_text()
                return len(written()) >= share or None

            await wait_for_event_async(look, what=f"{share} bytes of the log")

        with following(env, directory, "logs", "run-1", "--follow") as client:
            await goes_on(6)
            tap.cut_at = 20_000  # the next connection is cut in the middle of a message
            before = len(tap.sent)
            tap.cut()
            await goes_on(6)
            assert tap.cuts == 1 and len(tap.sent) >= before + 2

            one.kill_controller()
            before = len(tap.sent)
            allowed += 3
            processes.allow(allowed)
            await one.start_controller()
            await goes_on(6)
            assert len(tap.sent) > before

            processes.allow(EVENTS)
            await wait_for_event_async(lambda: client.poll() is not None or None, what="the stream's end")
        said = (directory / "err").read_text()
        assert client.returncode == failure.DONE, said
        assert "reconnecting" in said
        run_dir = one.directory / "runs" / "run-1"
        whole = logs_of(run_dir)
        assert len(whole) == ITERATIONS * LOG_BYTES and written() == whole

        # the same log, read without following, and the parts of it that are asked for
        async def client_says(*argv: str) -> bytes:
            done = await asyncio.to_thread(
                subprocess.run, [*CLIENT, *argv], cwd=REPOSITORY, env=env, capture_output=True,
                timeout=wait_bound(),
            )
            assert done.returncode == failure.DONE, done.stderr
            return done.stdout

        last = (run_dir / "iterations" / f"{ITERATIONS:04d}" / "output.jsonl").read_bytes()
        tail = b"".join(whole.splitlines(keepends=True)[-4:])
        assert await client_says("logs", "run-1") == whole
        assert await client_says("logs", "run-1", "--tail", "4") == tail
        assert await client_says("logs", "run-1", "--tail", "4", "--follow") == tail
        assert await client_says("logs", "run-1", "--tail", "0", "-f") == b""
        assert await client_says("logs", "run-1", "--iteration", str(ITERATIONS)) == last
        assert await client_says("logs", "run-1", "--iteration", "1", "-f") == whole[:LOG_BYTES]

        events = json.loads(await client_says("events", "run-1", "--json"))["items"]
        oracle = [(record["epoch"], record["seq"], record["content"])
                  for record in read_oracle(run_dir) if record["record"] == "event"]
        assert [(e["epoch"], e["seq"], json.loads(e["content"])) for e in events] == oracle
        lines = (await client_says("events", "run-1")).decode().splitlines()
        assert lines == ["  ".join(str(e[name]) for name in ("epoch", "seq", "content")) for e in events]


def test_what_is_followed_is_the_log_s_bytes_across_cuts_and_a_controller_restart(tmp_path) -> None:
    asyncio.run(followed(tmp_path))


# --- a scripted server --------------------------------------------------------------------------------


STREAM = head("200 OK", "Content-Type: text/event-stream; charset=utf-8", "Connection: close")


def message(name: str, data: dict, ident: str | None = None) -> bytes:
    first = "" if ident is None else f"id: {ident}\n"
    return f"{first}event: {name}\ndata: {json.dumps(data)}\n\n".encode()


def logged(text: str, ident: str) -> bytes:
    return message("log", {"iteration": 1, "unfinished": False, "text": text}, ident)


def follows(monkeypatch, tmp_path, answers: list[bytes], *more: str):
    """The exit code of a follow whose requests are answered by `answers` in turn, and the requests."""
    monkeypatch.setattr(follow, "FIRST_DELAY", 0.001)
    monkeypatch.setattr(follow, "MOST_DELAY", 0.001)
    left = list(answers)

    with Scripted(lambda path, headers: (left.pop(0), False)) as server:
        ended = cli.main(["logs", "run-1", "--follow", *more], environment(tmp_path, server.url))
    assert not left
    return ended, [path for path, _ in server.asked]


ENDED = message("end", {"epoch": 1, "verdict": "succeeded"})
BUSY = head("503 Service Unavailable", "Content-Length: 35", "Connection: close") + b'{"status": 503, "reason": "busy"}  '
STREAMED = "/api/v1/runs/run-1/logs/stream"


def test_a_stream_that_is_dropped_cut_or_refused_as_busy_goes_on_from_the_last_id(
    monkeypatch, tmp_path, capsysbinary
) -> None:
    ended, asked = follows(monkeypatch, tmp_path, [
        STREAM + b": keep-alive\n\n" + logged("one\n", "first") + message("dropped", {}),
        STREAM + message("source", {"state": "offline"}) + logged("two\n", "second") + b"id: third\nevent: lo",
        STREAM,  # nothing at all
        BUSY,
        STREAM + message("log", {"iteration": 1, "unfinished": False, "base64": "/wA="}, "fourth") + ENDED,
    ])
    said = capsysbinary.readouterr()
    assert (ended, said.out) == (failure.DONE, b"one\ntwo\n\xff\x00")
    assert asked == [STREAMED, f"{STREAMED}?cursor=first", *[f"{STREAMED}?cursor=second"] * 3]
    assert b"the node is offline" in said.err and said.err.count(b"reconnecting") == 2  # once an outage


@pytest.mark.parametrize("reason,code", [
    ("revoked", failure.DENIED), ("expired", failure.DENIED), ("bad_cursor", failure.REFUSED),
    ("history_incomplete", failure.UNREACHABLE), ("history_unreadable", failure.UNREACHABLE),
])
def test_a_stream_s_error_ends_the_following_with_its_code(monkeypatch, tmp_path, capsysbinary, reason, code) -> None:
    ended, _ = follows(monkeypatch, tmp_path, [STREAM + logged("one\n", "first") + message("error", {"reason": reason})])
    said = capsysbinary.readouterr()
    assert (ended, said.out) == (code, b"one\n")
    assert reason.encode() in said.err


def test_as_json_each_message_is_a_line(monkeypatch, tmp_path, capsysbinary) -> None:
    ended, _ = follows(monkeypatch, tmp_path, [
        STREAM + message("source", {"state": "offline"}) + logged("one\n", "first") + ENDED,
    ], "--json")
    assert ended == failure.DONE
    assert [json.loads(line) for line in capsysbinary.readouterr().out.splitlines()] == [
        {"event": "source", "state": "offline"},
        {"event": "log", "id": "first", "iteration": 1, "unfinished": False, "text": "one\n"},
        {"event": "end", "epoch": 1, "verdict": "succeeded"},
    ]


@pytest.mark.parametrize("answer", [b"", STREAM], ids=["nothing", "a refusal"])
def test_a_stream_that_was_never_had_is_not_waited_for(tmp_path, capsys, answer: bytes) -> None:
    refused = head("404 Not Found", "Content-Length: 29", "Connection: close") + b'{"reason": "run_not_found"}  '
    first = refused if answer else b""
    with Scripted(lambda path, headers: (first, False)) as server:
        ended = cli.main(["logs", "run-1", "--follow"], environment(tmp_path, server.url))
    assert ended == (failure.REFUSED if answer else failure.UNREACHABLE)
    assert len(server.asked) == 1
