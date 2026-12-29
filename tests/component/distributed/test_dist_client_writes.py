"""The client's writes (PRD G.1, D.3, D.4): every verb through the real API, the one request id of a write
and its retries, ``status --wait``, and the exit codes.

The cases of the real API run the controller, node-a's worker and launcher and a fake engine as processes,
under ``auth: token``, and the client over its environment. The others ask a server of the test for the
answers a controller seldom gives.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import os
import socket
import socketserver
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.client import cli, connection, failure
from ralphd.dist.protocol import codec
from ralphd.testing.distfake.engine import read_oracle
from tests.component.distributed.test_dist_client_follow import CLIENT, following
from tests.component.distributed.test_dist_client_pull import (
    Scripted,
    Tap,
    answer,
    environment,
    head,
)
from tests.component.distributed.test_dist_stream_restarts import (
    EVENTS,
    NODE,
    RUN,
    Deployment,
    deployed,
)
from tests.event_wait import scaled, wait_bound, wait_for_event_async

pytestmark = pytest.mark.component


# --- through the real API ----------------------------------------------------------------------------


class Client:
    """The client's command line with the first admin's token, run beside the test's loop."""

    def __init__(self, one: Deployment, home: Path, capsys: pytest.CaptureFixture) -> None:
        self.one = one
        self.home = home
        self.capsys = capsys
        self.said = ""  # to standard error, by the last command

    def environment(self, bearer: str | None = None) -> dict[str, str]:
        return environment(self.home, f"http://127.0.0.1:{self.one.api}", bearer or self.one.bearer)

    async def run(self, *argv: str, code: int = failure.DONE, bearer: str | None = None) -> str:
        """What the command wrote to standard output, its exit code being `code`."""
        self.capsys.readouterr()
        ended = await asyncio.to_thread(cli.main, list(argv), self.environment(bearer))
        out, self.said = self.capsys.readouterr()
        assert ended == code, (argv, ended, out, self.said)
        return out

    async def document(self, *argv: str, **expected: object) -> dict:
        return json.loads(await self.run(*argv, "--json", **expected))


def applied(one: Deployment, run: str = RUN) -> list[tuple[str, dict]]:
    """The kind and arguments of each command the engine of `run` applied."""
    return [
        (record["kind"], json.loads(record["arguments"]))
        for record in read_oracle(one.directory / "runs" / run) if record["record"] == "command"
    ]


async def engine_of(one: Deployment) -> None:
    """Wait until the worker has run-1's assignment as `live`: a command before that is `superseded`."""

    def live() -> bool | None:
        found = (one.directory / "state" / "assignments").glob("[!.]*")
        return any(json.loads(path.read_bytes()).get("state") == "live" for path in found) or None

    await wait_for_event_async(live, what="the worker to have run-1 live")


async def every_write(directory: Path, capsys: pytest.CaptureFixture) -> None:
    async with deployed() as one:
        client = Client(one, directory, capsys)
        await engine_of(one)
        files = {name: directory / name for name in ("payload.json", "ruling.md", "note.md")}
        files["payload.json"].write_text('{"events": 0, "outcome": "failed"}', encoding="utf-8")
        files["ruling.md"].write_text("accept it\n", encoding="utf-8")
        files["note.md"].write_text("seen\n", encoding="utf-8")

        # a second run, which its own script fails
        made = await client.document(
            "start", "--run-id", "run-2", "--node", NODE, "--payload", str(files["payload.json"])
        )
        assert made["run"] == "run-2"
        waited = await client.document("status", "run-2", "--wait", code=failure.REFUSED)
        assert (waited["verdict"], waited["epoch"], waited["run"]["run_id"]) == ("failed", 1, "run-2")

        # the five kinds, each applied by the engine once, with the arguments of the verb's options
        sent = [
            ("steer", ["go left", "--name", "first"], {"message": "go left", "name": "first"}),
            ("budget", ["+5", "--approaches", "1", "--spend", "worker=+2"],
             {"iterations": "+5", "approaches": "1", "spend": ["worker=+2"]}),
            ("answer", ["--waive", "F1", "F2", "--accept", "F3", "--cure-rounds", "0", "--note-file",
                        str(files["note.md"])],
             {"waive": ["F1", "F2"], "accept": ["F3"], "cure_rounds": 0, "note": "seen\n"}),
            ("rule", ["--file", str(files["ruling.md"])], {"message": "accept it\n"}),
            ("amend", ["001", "drop the clause", "--waive"],
             {"task_id": "001", "text": "drop the clause", "waive": True}),
        ]
        for verb, options, _ in sent:
            answered = await client.document(verb, RUN, *options)
            assert (answered["state"], answered["answer"]) == ("answered", "ok"), answered
        assert applied(one) == [(verb, arguments) for verb, _, arguments in sent]

        ended = await client.document("abort", RUN)
        assert (ended["state"], ended["answer"]) == ("answered", "stopped"), ended
        waited = await client.document("status", RUN, "--wait", code=failure.REFUSED)
        assert (waited["verdict"], waited["epoch"]) == ("aborted", 1)

        again = await client.document("resume", RUN)
        assert (again["run"], again["epoch"]) == (RUN, 2)
        one.processes.allow(EVENTS)
        line = await client.run("status", RUN, "--wait")
        assert line.startswith(f"{RUN}  node={NODE}  ") and line.endswith("  verdict=succeeded\n")

        # tokens
        token = await client.document("token", "create", "looker", "--role", "viewer", "--expires-days", "2",
                                      "--action", "runs", "--action", "whoami")
        assert token["name"] == "looker" and token["token"].startswith("rdc_t_")
        assert "looker" in await client.run("whoami", bearer=token["token"])
        listed = (await client.document("token", "ls"))["items"]
        assert [(item["name"], item["actions"]) for item in listed][1:] == [("looker", ["runs", "whoami"])]
        assert f"{token['id']}  viewer  looker  " in await client.run("token", "ls")
        assert (await client.document("token", "revoke", token["id"]))["id"] == token["id"]
        await client.run("whoami", bearer=token["token"], code=failure.DENIED)
        assert "revoked " in await client.run("token", "ls")

        # nodes
        enrolment = await client.document("node", "token", "node-b", "--expires-hours", "1")
        assert enrolment["node"] == "node-b" and enrolment["token"]
        assert await client.run("node", "revoke", "node-b") == "node: node-b\n"
        await client.run("node", "revoke", "node-c", code=failure.REFUSED)
        assert "node_not_found" in client.said
        await client.run("node", "revoke", NODE)
        nodes = (await client.document("nodes"))["items"]
        assert [item["revoked"] for item in nodes if item["node"] == NODE] == [True]


def test_every_write_works_through_the_real_api(tmp_path, capsys) -> None:
    asyncio.run(every_write(tmp_path, capsys))


async def lost_responses(directory: Path, capsys: pytest.CaptureFixture) -> None:
    async with deployed() as one, Tap(lambda: one.api) as tap:
        await engine_of(one)
        env = environment(directory, tap.url, one.bearer)

        async def lost_then_done(*argv: str) -> dict:
            """The command, the answer to whose first request is lost on the way."""
            tap.cut_at, before = 0, len(tap.asked())
            cuts = tap.cuts
            capsys.readouterr()
            ended = await asyncio.to_thread(cli.main, [*argv, "--json"], env)
            out, said = capsys.readouterr()
            assert ended == failure.DONE, said
            assert tap.cuts == cuts + 1 and "asking again" in said
            ids = [asked["idempotency-key"] for asked in tap.asked()[before:]]
            assert len(ids) == 2 and len(set(ids)) == 1, ids
            replayed = Client(one, directory, capsys)
            rows = (await replayed.document("audit", "--newest"))["items"]
            assert [row["outcome"] for row in rows if row["request_id"] == ids[0]] == ["replayed", "accepted"]
            return json.loads(out)

        assert (await lost_then_done("steer", RUN, "once"))["answer"] == "ok"
        assert applied(one) == [("steer", {"message": "once"})]

        made = await lost_then_done("start", "--node", NODE)
        assert made["run"].startswith("run-")  # named after the request id, so the retry asks for the same
        jobs = (await Client(one, directory, capsys).document("audit", "--action", "submit"))["items"]
        assert [row["outcome"] for row in jobs if row["target"] == made["run"]] == ["accepted", "replayed"]

        lost = await lost_then_done("token", "create", "once", "--role", "viewer")
        assert lost["name"] == "once" and "token" not in lost  # it was in the answer that was lost
        listed = (await Client(one, directory, capsys).document("token", "ls"))["items"]
        assert [item["name"] for item in listed].count("once") == 1


def test_a_lost_response_and_its_retry_have_one_effect(tmp_path, capsys) -> None:
    asyncio.run(lost_responses(tmp_path, capsys))


async def waited_for(directory: Path) -> None:
    async with deployed() as one, Tap(lambda: one.api) as tap:
        await engine_of(one)
        token_file = directory / "token"
        token_file.write_text(one.bearer, encoding="ascii")
        token_file.chmod(0o600)
        env = {"HOME": str(directory), "PATH": "/usr/bin:/bin"}
        assert cli.main(["context", "add", "c", "--url", tap.url, "--token-file", str(token_file)], env) == 0
        assert cli.main(["context", "use", "c"], env) == 0

        def streams() -> int:
            return sum("/events/stream" in asked[""] for asked in tap.asked())

        async def asked_again(client, before: int) -> None:
            def look():
                assert client.poll() is None, (directory / "err").read_text()
                return streams() > before or None

            await wait_for_event_async(look, what="the event stream to be asked for again")

        assert await asyncio.to_thread(cli.main, ["steer", RUN, "through a context"], env) == 0

        with following(env, directory, "status", RUN, "--wait") as client:
            await asked_again(client, 0)

            one.kill_worker()  # and it stays away
            before = streams()
            one.kill_controller()
            await one.start_controller()
            await asked_again(client, before)

            before = streams()
            tap.cut()
            await asked_again(client, before)

            one.processes.allow(EVENTS)  # the engine goes on without its worker
            one.start_worker()
            await wait_for_event_async(lambda: client.poll() is not None or None, what="the verdict")
        said = (directory / "err").read_text()
        assert client.returncode == failure.DONE, said
        assert "reconnecting" in said
        assert (directory / "out").read_text().endswith("  verdict=succeeded\n")


def test_status_wait_outlasts_a_controller_restart_and_an_offline_worker(tmp_path) -> None:
    assert CLIENT[-1] == "ralphd.dist.client"
    asyncio.run(waited_for(tmp_path))


# --- a scripted server -------------------------------------------------------------------------------


def document(body: dict, status: str = "200 OK") -> bytes:
    return answer(json.dumps(body).encode(), "Content-Type: application/json", status=status)


def refused(status: str, reason: str) -> bytes:
    return document({"ok": False, "status": int(status.split()[0]), "reason": reason}, status)


PENDING = document({"id": "i", "state": "pending"}, "202 Accepted")
LOST = b""  # nothing, and the connection is closed


def answered_as(word: str) -> bytes:
    return document({"id": "i", "state": "answered", "answer": word, "result": None})


class Answers:
    """Each request gets the next answer, the last one from then on; `LOST` closes the connection."""

    def __init__(self, *answers: bytes) -> None:
        self.answers = list(answers)

    def __call__(self, path: str, headers: dict[str, str]) -> tuple[bytes, bool]:
        said = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return said, said != LOST


def ids(server: Scripted) -> list[str]:
    return [headers["idempotency-key"] for _, headers in server.asked]


def client(directory: Path, url: str, *argv: str) -> int:
    return cli.main(list(argv), environment(directory, url, "rdc_t_test"))


WRITES = {
    "start": (["start", "--run-id", "r"], "POST", "/api/v1/runs", {"run": "r", "payload": {}}),
    "resume": (["resume", "a b/c"], "POST", "/api/v1/runs/a%20b%2Fc/resume", {}),
    "abort": (["abort", "r"], "POST", "/api/v1/runs/r/abort", {}),
    "steer": (["steer", "r", "m"], "POST", "/api/v1/runs/r/commands/steer", {"arguments": {"message": "m"}}),
    "budget": (["budget", "r", "7"], "POST", "/api/v1/runs/r/commands/budget", {"arguments": {"iterations": "7"}}),
    "answer": (["answer", "r"], "POST", "/api/v1/runs/r/commands/answer", {"arguments": {}}),
    "rule": (["rule", "r", "--file", os.devnull], "POST", "/api/v1/runs/r/commands/rule",
             {"arguments": {"message": ""}}),
    "amend": (["amend", "r", "--wave", "--status", "s"], "POST", "/api/v1/runs/r/commands/amend",
              {"arguments": {"status": "s", "wave": True}}),
    "node-token": (["node", "token", "n"], "POST", "/api/v1/nodes/enrolment-tokens", {"node": "n"}),
    "node-revoke": (["node", "revoke", "a/n"], "DELETE", "/api/v1/nodes/a%2Fn/key", {}),
    "token-create": (["token", "create", "t", "--role", "viewer"], "POST", "/api/v1/tokens",
                     {"name": "t", "role": "viewer"}),
    "token-revoke": (["token", "revoke", "i"], "DELETE", "/api/v1/tokens/i", {}),
}


@pytest.mark.parametrize("write", WRITES)
def test_each_write_has_its_own_id_and_is_asked_again_under_it(tmp_path, write: str) -> None:
    argv, method, path, body = WRITES[write]
    done = document({"id": "i"})
    with Scripted(Answers(LOST, PENDING, done)) as server:
        assert client(tmp_path, server.url, *argv) == failure.DONE
        assert [asked for asked, _ in server.asked] == [path] * 3
        assert server.sent == [(method, codec.canonical_dumps(body))] * 3
        first = ids(server)
        assert len(set(first)) == 1 and len(first[0]) == 32
        headers = server.asked[0][1]
        assert (headers["content-type"], headers["authorization"]) == ("application/json", "Bearer rdc_t_test")
    with Scripted(Answers(done)) as server:
        assert client(tmp_path, server.url, *argv) == failure.DONE
        assert ids(server) != first[:1]


def test_the_id_that_is_given_is_the_one_sent(tmp_path) -> None:
    with Scripted(Answers(LOST, document({"job": "j", "run": "r"}))) as server:
        assert client(tmp_path, server.url, "start", "--request-id", "mine", "--node", "n") == failure.DONE
        assert ids(server) == ["mine", "mine"]
        first = json.loads(server.sent[0][1])
    with Scripted(Answers(document({"job": "j", "run": "r"}))) as server:
        assert client(tmp_path, server.url, "start", "--request-id", "mine", "--node", "n") == failure.DONE
        assert json.loads(server.sent[0][1]) == first  # the run too, though none was named


@pytest.mark.parametrize("status, reason, code", [
    ("503 Service Unavailable", "stopped", failure.REFUSED),
    ("503 Service Unavailable", "node_unreachable", failure.REFUSED),
    ("409 Conflict", "command_id_reused", failure.REFUSED),
    ("401 Unauthorized", "revoked", failure.DENIED),
])
def test_a_refusal_is_not_asked_again(tmp_path, capsys, status: str, reason: str, code: int) -> None:
    with Scripted(Answers(refused(status, reason))) as server:
        assert client(tmp_path, server.url, "abort", "r", "--json") == code
        assert len(server.asked) == 1
    out, said = capsys.readouterr()
    assert json.loads(out)["reason"] == reason and "unknown" not in said


def unknown(said: str, server: Scripted) -> bool:
    return f"run the same command again with --request-id {ids(server)[0]}" in said


@pytest.mark.parametrize("answers", [
    pytest.param([document({}, "502 Bad Gateway")], id="a-gateway"),
    pytest.param([answer(b"<html>")], id="no-document"),
    pytest.param([LOST, answer(b"<html>")], id="a-lost-answer-then-no-document"),
])
def test_an_answer_that_is_no_controller_s_leaves_the_outcome_unknown(tmp_path, capsys, answers) -> None:
    with Scripted(Answers(*answers)) as server:
        assert client(tmp_path, server.url, "abort", "r") == failure.UNKNOWN
        assert unknown(capsys.readouterr().err, server)


# --- one case for each exit code -----------------------------------------------------------------------


def test_exit_code_0_is_done(tmp_path, capsys) -> None:
    with Scripted(Answers(answered_as("ok"))) as server:
        assert client(tmp_path, server.url, "steer", "r", "m") == 0
    assert capsys.readouterr().out == "id: i\nstate: answered\nanswer: ok\nresult: null\n"


def test_exit_code_1_is_refused(tmp_path, capsys) -> None:
    with Scripted(Answers(refused("409 Conflict", "held"))) as server:
        assert client(tmp_path, server.url, "resume", "r") == 1
    assert "refused: 409 held" in capsys.readouterr().err
    with Scripted(Answers(answered_as("engine_gone"))) as server:
        assert client(tmp_path, server.url, "steer", "r", "m") == 1


@pytest.mark.parametrize("argv", [
    ["steer", "r"], ["steer", "r", "m", "--now"], ["budget", "r"], ["amend", "r"], ["rule", "r"],
    ["abort", "r", "--reason", "x"], ["start", "--prd", "p.md"], ["resume", "r", "--iterations", "+1"],
    ["rm", "r"], ["rm", "r", "--yes", "--force"], ["abort", "r", "--request-id", " x"],
    ["abort", "r", "--timeout", "0"], ["start", "--payload", os.devnull],
    ["budget", "r", "5", "--timeout", "+600"],
])
def test_exit_code_2_is_usage_and_nothing_is_sent(tmp_path, capsys, argv: list[str]) -> None:
    with Scripted(Answers(document({}))) as server:
        assert client(tmp_path, server.url, *argv) == 2
        assert not server.asked
    said = capsys.readouterr().err
    if argv[0] == "rm":
        assert "`rm` is not offered until v1.0-c" in said
    for option in ("--now", "--reason", "--prd", "--iterations"):
        if option in argv:
            assert f"{option} is not offered: it needs the real engine" in said


def test_exit_code_3_is_not_allowed(tmp_path) -> None:
    with Scripted(Answers(refused("403 Forbidden", "not_allowed"))) as server:
        assert client(tmp_path, server.url, "abort", "r") == 3


@contextlib.contextmanager
def nobody_there():
    """The URL of a port that refuses every connection for as long as this lasts."""
    with socket.socket() as bound:
        bound.bind(("127.0.0.1", 0))
        yield f"http://127.0.0.1:{bound.getsockname()[1]}"


def test_exit_code_4_is_unreachable_and_nothing_was_sent(tmp_path, capsys) -> None:
    with nobody_there() as url:
        assert client(tmp_path, url, "abort", "r") == 4
    said = capsys.readouterr().err
    assert "is unreachable" in said and "--request-id" not in said and "asking again" not in said


@pytest.mark.parametrize("answers", [
    pytest.param([answered_as("indeterminate")], id="indeterminate"),
    pytest.param([PENDING, refused("401 Unauthorized", "revoked")], id="revoked-while-pending"),
    pytest.param([LOST, refused("401 Unauthorized", "revoked")], id="revoked-after-a-lost-answer"),
])
def test_exit_code_5_is_an_outcome_that_is_not_known(tmp_path, capsys, answers: list[bytes]) -> None:
    with Scripted(Answers(*answers)) as server:
        assert client(tmp_path, server.url, "abort", "r") == 5
        said = capsys.readouterr().err
        assert "unknown" in said
        assert unknown(said, server) == (len(answers) > 1)


@pytest.mark.parametrize("last", [PENDING, LOST], ids=["pending", "lost"])
def test_exit_code_124_is_the_timeout_passed(tmp_path, capsys, last: bytes) -> None:
    with Scripted(Answers(last)) as server:
        assert client(tmp_path, server.url, "abort", "r", "--timeout", str(scaled(1))) == 124
        assert len(server.asked) > 1 and len(set(ids(server))) == 1
        said = capsys.readouterr().err
        assert "--timeout passed" in said and unknown(said, server)


def slowly(whole: bytes, at_once: int = 0) -> Iterator[bytes]:
    """`whole` but for its first bytes a few at a time, never long apart, over six times `LIMIT`."""
    yield whole[:at_once]
    rest = whole[at_once:]
    size = -(-len(rest) // 120)
    for start in range(0, len(rest), size):
        threading.Event().wait(LIMIT / 20)
        yield rest[start:start + size]


LIMIT = scaled(2)
SLOW = answered_as("o" * 1000)
SLOW_CHUNKS = head("200 OK", "Transfer-Encoding: chunked") + b"".join(
    b"1\r\n%c\r\n" % byte for byte in SLOW.partition(b"\r\n\r\n")[2]
) + b"0\r\n\r\n"


@pytest.mark.parametrize("whole, at_once", [
    pytest.param(SLOW, 0, id="head"),
    pytest.param(SLOW, SLOW.index(b"\r\n\r\n") + 4, id="body"),
    pytest.param(SLOW_CHUNKS, SLOW_CHUNKS.index(b"\r\n\r\n") + 4, id="chunks"),
])
def test_an_answer_that_comes_slowly_does_not_outlast_the_timeout(tmp_path, capsys, whole, at_once) -> None:
    answers = [LOST]

    def script(path: str, headers: dict[str, str]):
        return (answers.pop(), False) if answers else (slowly(whole, at_once), True)

    with Scripted(script) as server:
        assert client(tmp_path, server.url, "start", "--run-id", "r", "--timeout", str(LIMIT)) == 124
        assert len(ids(server)) == 2 and len(set(ids(server))) == 1
        out, said = capsys.readouterr()
        assert not out and "--timeout passed" in said and unknown(said, server)


def test_a_wait_does_not_outlast_its_timeout_on_a_line_that_comes_slowly(tmp_path, capsys) -> None:
    stream = head("200 OK", "Content-Type: text/event-stream", "Connection: close")
    line = b": " + b"x" * 1000 + b"\n"
    given: list[bytes] = []

    def script(path: str, headers: dict[str, str]):
        return (given.append(piece) or piece for piece in slowly(stream + line, len(stream))), True

    with Scripted(script) as server:
        assert client(tmp_path, server.url, "status", "r", "--wait", "--timeout", str(LIMIT)) == 124
        assert len(b"".join(given)) < len(stream + line)  # it did not wait for the line's end
    assert "--timeout passed" in capsys.readouterr().err


def test_a_handshake_that_comes_slowly_does_not_outlast_the_timeout(tmp_path, capsys) -> None:
    record = b"\x16\x03\x03\x3f\xff"  # the head of the longest record of a handshake

    class Handler(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            with contextlib.suppress(ConnectionError):
                for piece in slowly(record + bytes(1000), len(record)):
                    self.request.sendall(piece)

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as server:
        server.daemon_threads = True
        serving = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        serving.start()
        url = f"https://127.0.0.1:{server.server_address[1]}"
        try:
            assert client(tmp_path, url, "abort", "r", "--timeout", str(LIMIT)) == 124
        finally:
            server.shutdown()
            serving.join(wait_bound())
    said = capsys.readouterr().err
    assert "--timeout passed" in said and "--request-id" not in said  # nothing of the write was sent


def test_a_name_that_is_looked_up_slowly_does_not_outlast_the_timeout(tmp_path, capsys, monkeypatch) -> None:
    found = threading.Event()
    lookup = socket.getaddrinfo

    def slow(*args, **options):
        found.wait(wait_bound())
        return lookup("127.0.0.1", *args[1:], **options)

    monkeypatch.setattr(socket, "getaddrinfo", slow)
    try:
        assert client(tmp_path, "https://controller.example", "abort", "r", "--timeout", str(LIMIT)) == 124
        assert not found.is_set()
    finally:
        found.set()
    said = capsys.readouterr().err
    assert "--timeout passed" in said and "--request-id" not in said


@contextlib.contextmanager
def input_of(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[bytes], None]]:
    """A pipe as standard input; what is yielded writes the last of it and ends it."""
    taken, given = os.pipe()

    def end(rest: bytes) -> None:
        nonlocal given
        if given is not None:
            os.write(given, rest)
            os.close(given)
            given = None

    with open(taken, encoding="utf-8") as read:
        monkeypatch.setattr(sys, "stdin", read)
        try:
            yield end
        finally:
            end(b"")


@pytest.mark.parametrize("argv", [
    ["start", "--payload", "-"], ["resume", "r", "--payload", "-"], ["steer", "r", "--file", "-"],
    ["rule", "r", "--file", "-"], ["answer", "r", "--note-file", "-"], ["amend", "r", "t", "--file", "-"],
    ["rule", "r", "--file", "FIFO"],
], ids=["start", "resume", "steer", "rule", "answer", "amend", "a-named-pipe"])
def test_input_that_does_not_end_before_the_timeout_is_never_sent(tmp_path, capsys, monkeypatch, argv) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    argv = [str(fifo) if word == "FIFO" else word for word in argv]
    with Scripted(Answers(LOST, document({}))) as server, input_of(monkeypatch) as end:
        assert client(tmp_path, server.url, *argv, "--timeout", "0.3") == 124
        end(b"{}")  # it comes after all, and nobody takes it
        assert not server.asked
    said = capsys.readouterr().err
    assert "--timeout passed" in said and "nothing was sent" in said and "--request-id" not in said


def test_the_time_until_the_input_ends_is_part_of_the_timeout(tmp_path, monkeypatch) -> None:
    def script(path: str, headers: dict[str, str]):
        threading.Event().wait(LIMIT * 0.8)  # within a whole `LIMIT`, not within what is left of it
        return document({}), True

    with Scripted(script) as server, input_of(monkeypatch) as end:
        later = threading.Timer(LIMIT * 0.6, end, [b"{}"])
        later.start()
        assert client(tmp_path, server.url, "start", "--payload", "-", "--timeout", str(LIMIT)) == 124
        later.join(wait_bound())


def test_input_that_comes_in_pieces_is_sent_whole(tmp_path, monkeypatch) -> None:
    with Scripted(Answers(LOST, document({}))) as server, input_of(monkeypatch) as end:
        def give() -> None:
            os.write(writer, b'{"a": ')
            threading.Event().wait(0.2)
            os.close(writer)
            end(b"1}")

        # the first piece through a second end of the same pipe
        writer = os.open(f"/proc/self/fd/{sys.stdin.fileno()}", os.O_WRONLY)
        giving = threading.Thread(target=give)
        giving.start()
        assert client(tmp_path, server.url, "start", "--run-id", "r", "--payload", "-") == 0
        giving.join(wait_bound())
        assert [json.loads(body) for _, body in server.sent] == [{"payload": {"a": 1}, "run": "r"}] * 2


def test_the_process_ends_at_the_timeout_though_its_input_does_not(tmp_path) -> None:
    with Scripted(Answers(document({}))) as server:
        with subprocess.Popen(
            [*CLIENT, "steer", "r", "--file", "-", "--timeout", "0.3"], stdin=subprocess.PIPE,
            stderr=subprocess.PIPE, env=environment(tmp_path, server.url, "rdc_t_test"),
        ) as running:
            try:
                assert running.wait(wait_bound()) == 124  # its standard input is still open
                said = running.stderr.read().decode()
            finally:
                running.kill()
        assert said.startswith("ralphd client: --timeout passed") and said.count("\n") == 1
        assert not server.asked


def test_another_client_s_lock_does_not_outlast_the_timeout(tmp_path, capsys) -> None:
    with Scripted(Answers(document({"controller_id": "c"}))) as server:
        assert client(tmp_path, server.url, "context", "add", "one", "--url", server.url) == 0
        held = os.open(tmp_path / ".config/ralphd", os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(held, fcntl.LOCK_EX)
            assert client(tmp_path, "one", "abort", "r", "--timeout", str(scaled(1))) == 124
        finally:
            os.close(held)
        assert {path for path, _ in server.asked} == {"/api/v1/meta"}
        said = capsys.readouterr().err
        assert "--timeout passed" in said and "--request-id" not in said
        assert client(tmp_path, "one", "abort", "r") == 0


def test_the_list_of_the_tokens_does_not_outlast_the_timeout(tmp_path, capsys) -> None:
    silent = head("200 OK", "Content-Length: 1000")
    with Scripted(lambda path, headers: (silent, True)) as server:
        assert client(tmp_path, server.url, "token", "ls", "--timeout", str(scaled(1))) == 124
    assert "--timeout passed" in capsys.readouterr().err


def test_a_long_request_arrives_whole_and_one_that_is_not_taken_ends_at_the_timeout(tmp_path) -> None:
    body = bytes(range(256)) * (32 << 10)  # more than the sockets of both ends hold
    with Scripted(Answers(document({}))) as server:
        asking = connection.Connection(connection.address(server.url))
        assert asking.ask("POST", "/", headers={"Idempotency-Key": "i"}, body=body) == (200, b"{}")
        asking.close()
        assert server.sent == [("POST", body)]
    with socket.create_server(("127.0.0.1", 0)) as server:  # nothing reads what comes
        asking = connection.Connection(connection.Address("http", "127.0.0.1", server.getsockname()[1]))
        asking.within(LIMIT)
        with pytest.raises(failure.Failed) as ended:
            asking.ask("POST", "/", body=body)
        assert ended.value.code == failure.TIMEOUT


def test_a_wait_without_a_verdict_ends_at_its_timeout(tmp_path, capsys) -> None:
    silent = head("200 OK", "Content-Type: text/event-stream", "Content-Length: 1000") + b": keep-alive\n\n"
    with Scripted(lambda path, headers: (silent, True)) as server:
        assert client(tmp_path, server.url, "status", "r", "--wait", "--timeout", str(scaled(1))) == 124
    assert "--timeout passed" in capsys.readouterr().err


@pytest.mark.parametrize("verdict, code", [("succeeded", 0), ("failed", 1), ("aborted", 1)])
def test_a_wait_ends_as_the_verdict_says(tmp_path, verdict: str, code: int) -> None:
    stream = head("200 OK", "Content-Type: text/event-stream", "Connection: close")
    stream += f'event: end\ndata: {{"epoch": 1, "verdict": "{verdict}"}}\n\n'.encode()

    def script(path: str, headers: dict[str, str]) -> tuple[bytes, bool]:
        if "/events/stream" in path:
            assert path == "/api/v1/runs/r/events/stream?tail=0"
            return stream, False
        return document({"run_id": "r"}), True

    with Scripted(script) as server:
        assert client(tmp_path, server.url, "status", "r", "--wait") == code
