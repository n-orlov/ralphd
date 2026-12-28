"""The client's reads (PRD G.1): each prints what the API answers, plain and with ``--json``; what is stale
is marked in both; an option that needs the real engine is refused by name; and on a terminal the control
characters of what a run produced are escaped, unless ``--raw``.

The first cases ask the real controller, with node-a's worker linked to it and run-1's history written.
The terminal cases run the client as a process whose standard output is a pty, against a server of the
test that puts control characters into all it answers.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import os
import pty
import re
import subprocess
import tty
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.client import cli, failure, session, views
from tests.component.distributed.test_dist_api_gate import listening, token
from tests.component.distributed.test_dist_client_follow import CLIENT, STREAM, message
from tests.component.distributed.test_dist_client_pull import Scripted, answer, environment
from tests.component.distributed.test_dist_history_reads import raw, world, written  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_stream_viewers import REPOSITORY
from tests.component.distributed.test_dist_worker_start import node  # noqa: F401 - a fixture
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component


class Asking:
    """The client over the real API, and the API asked the same directly."""

    def __init__(self, port: int, bearer: str, home: Path, capsys) -> None:
        self.port = port
        self.bearer = bearer
        self.env = environment(home, f"http://127.0.0.1:{port}", bearer)
        self.capsys = capsys

    async def ran(self, *argv: str) -> tuple[int, bytes, str]:
        self.capsys.readouterr()
        ended = await asyncio.to_thread(cli.main, list(argv), self.env)
        said = self.capsys.readouterr()
        return ended, said.out, said.err.decode()

    async def says(self, *argv: str) -> bytes:
        ended, out, err = await self.ran(*argv)
        assert ended == failure.DONE, err
        return out

    async def lines(self, *argv: str) -> list[str]:
        return (await self.says(*argv)).decode().splitlines()

    async def document(self, *argv: str) -> dict:
        return json.loads(await self.says(*argv, "--json"))

    async def api(self, path: str) -> bytes:
        status, _, body = await raw(self.port, f"/api/v1/{path}", self.bearer)
        assert status == 200, body
        return body

    async def answers(self, path: str) -> dict:
        return json.loads(await self.api(path))


@contextlib.asynccontextmanager
async def serving(world, node, home: Path, capsys, *, linked: asyncio.Event | None = None):  # noqa: F811
    """`Asking` over `world`, with node-a's worker welcomed. When `linked` is given, the worker runs until
    it is set, and the controller goes on serving without it."""
    linked = linked or asyncio.Event()
    async with node.launching(), world.listening() as url:
        await node.take_assignments()
        written(node, finished=True)

        async def worker() -> None:
            async with node.running(url):
                await linked.wait()

        running = asyncio.create_task(worker())
        try:
            async with listening(world) as port:
                await world.welcomed()
                await wait_for_event_async(lambda: node.clock.armed_in(1000) or None, what="the heartbeat timer")
                yield Asking(port, token(world, "admin"), home, capsys), running
        finally:
            linked.set()
            await running


async def test_each_read_prints_what_the_api_answers(world, node, tmp_path, capsysbinary, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(session, "PAGE", 1)  # every listing of more than one row is walked
    monkeypatch.setattr(views, "TAIL_BYTES", 8)  # and `--tail` has to read on
    run = "runs/run-1"
    async with serving(world, node, tmp_path, capsysbinary) as (asking, _):
        whole = await asking.answers("runs?limit=100")
        assert await asking.document("runs") == {"items": whole["items"]}
        assert [line.split()[0] for line in await asking.lines("runs")] == [r["run_id"] for r in whole["items"]]
        assert not any("stale" in line for line in await asking.lines("runs"))

        row = await asking.answers(run)
        state = await asking.answers(f"{run}/status")
        assert await asking.document("status", "run-1") == {"run": row, "status": state}
        first, *rest = await asking.lines("status", "run-1")
        assert first.startswith("run-1  node=node-a") and json.loads("\n".join(rest)) == state

        plan = await asking.answers(f"{run}/tasks")
        assert await asking.document("tasks", "run-1") == plan
        assert await asking.lines("tasks", "run-1") == [
            f"{one['id']}  {one['status']}  {one['title']}" for one in plan["tasks"]
        ]

        documents = (await asking.answers(f"{run}/documents"))["items"]
        assert len(documents) == 4
        assert await asking.document("docs", "run-1") == {"items": documents}
        assert await asking.lines("docs", "run-1") == [f"{one['size']}  {one['name']}" for one in documents]
        notes = await asking.api(f"{run}/documents/notes.md")
        assert await asking.says("docs", "run-1", "notes.md") == notes
        assert await asking.document("docs", "run-1", "notes.md") == {"name": "notes.md", "text": notes.decode()}

        cost = await asking.answers(f"{run}/cost")
        assert await asking.document("cost", "run-1") == cost
        lines = await asking.lines("cost", "run-1")
        assert len(lines) == len(cost["items"]) + 1 and lines[-1].startswith("total: ")
        assert json.loads(lines[-1].removeprefix("total: ")) == cost["total"]

        logs = await asking.api(f"{run}/logs")
        second = await asking.api(f"{run}/logs?iteration=2")
        assert await asking.says("logs", "run-1") == logs
        assert await asking.says("logs", "run-1", "--iteration", "2") == second
        windows = [json.loads(line) for line in await asking.lines("logs", "run-1", "--json")]
        assert b"".join(
            w["text"].encode() if "text" in w else base64.b64decode(w["base64"]) for w in windows
        ) == logs
        assert windows[-1]["eof"] and windows[-1]["next"]
        for lines_wanted in (0, 1, 2, 100_000):
            tail = b"".join(logs.splitlines(keepends=True)[-lines_wanted:]) if lines_wanted else b""
            assert await asking.says("logs", "run-1", "--tail", str(lines_wanted)) == tail

        record = (await asking.answers(f"{run}/iterations?limit=500"))["items"][1]
        assert record["number"] == 2
        shown = await asking.says("iteration", "run-1", "2")
        assert shown.endswith(b"\n\n" + second) and b"number: 2\n" in shown
        assert await asking.says("iteration", "run-1", "2", "--no-log") == shown[: -len(second) - 1]
        assert await asking.document("iteration", "run-1", "2") == {
            "iteration": record, "log": {"text": second.decode()},
        }
        ended, out, err = await asking.ran("iteration", "run-1", "3")
        assert (ended, out) == (failure.REFUSED, b"") and "no iteration 3" in err

        files = (await asking.answers(f"{run}/artifacts?limit=500"))["items"]
        assert await asking.document("artifacts", "run-1") == {"items": files}
        assert await asking.lines("artifacts", "run-1", "ls") == [f"{f['size']}  {f['name']}" for f in files]
        report = await asking.api(f"{run}/artifacts/report.txt")
        assert await asking.says("artifacts", "run-1", "show", "report.txt") == report

        events = (await asking.answers("events?run=run-1&limit=100"))["items"]
        assert await asking.document("events", "run-1") == {"items": events}

        nodes = await asking.answers("nodes")
        assert await asking.document("nodes") == nodes
        assert await asking.lines("nodes") == ["node-a  online", "node-b  offline"]

        token(world, "viewer")  # a second row at least
        listed = (await asking.document("audit"))["items"]
        assert len(listed) > 1 and listed == (await asking.answers("audit?limit=100"))["items"]
        assert (await asking.document("audit", "--newest"))["items"] == listed[::-1]
        made = (await asking.document("audit", "--action", "token_create"))["items"]
        assert made and made == [one for one in listed if one["action"] == "token_create"]
        assert (await asking.document("audit", "--action", "nothing"))["items"] == []
        assert len(await asking.lines("audit")) == len(listed)

        ended, _, err = await asking.ran("status", "no-such-run")
        assert ended == failure.REFUSED and "run_not_found" in err
        ended, out, _ = await asking.ran("tasks", "no-such-run", "--json")
        assert (ended, json.loads(out)["reason"]) == (failure.REFUSED, "run_not_found")


async def test_what_is_stale_is_marked_plain_and_as_json(world, node, tmp_path, capsysbinary) -> None:  # noqa: F811
    away = asyncio.Event()
    async with serving(world, node, tmp_path, capsysbinary, linked=away) as (asking, worker):
        away.set()
        await worker
        await wait_for_event_async(
            lambda: "node-a" not in world.controller.links or None, what="the link to be gone"
        )

        [row] = [one for one in (await asking.document("runs"))["items"] if one["run_id"] == "run-1"]
        assert row["stale"] is True and row["last_contact"]
        [line] = [one for one in await asking.lines("runs") if one.startswith("run-1 ")]
        assert f"stale (last contact {row['last_contact']})" in line
        assert await asking.lines("nodes") == ["node-a  offline", "node-b  offline"]

        ended, out, err = await asking.ran("status", "run-1")
        assert ended == failure.UNREACHABLE
        assert f"stale (last contact {row['last_contact']})" in out.decode()
        assert "history is unavailable; node-a is stale" in err
        ended, out, _ = await asking.ran("status", "run-1", "--json")
        said = json.loads(out)
        assert (ended, said["run"], said["status"]) == (failure.UNREACHABLE, row, None)
        assert (said["refusal"]["stale"], said["refusal"]["history"]) == (True, "unavailable")

        for argv in (
            ["tasks", "run-1"], ["docs", "run-1"], ["docs", "run-1", "notes.md"], ["cost", "run-1"],
            ["logs", "run-1"], ["logs", "run-1", "--tail", "1"], ["logs", "run-1", "--follow", "--tail", "1"],
            ["iteration", "run-1", "1"], ["artifacts", "run-1"], ["artifacts", "run-1", "show", "report.txt"],
        ):
            ended, out, err = await asking.ran(*argv)
            assert (ended, out) == (failure.UNREACHABLE, b"") and "node-a is stale" in err, (argv, err)
            ended, out, _ = await asking.ran(*argv, "--json")
            said = json.loads(out)
            assert (ended, said["stale"], said["history"]) == (failure.UNREACHABLE, True, "unavailable"), argv


@pytest.mark.parametrize(
    "argv,option",
    [
        (["runs", "--state", "running"], "--state"),
        (["runs", "--sort", "cost"], "--sort"),
        (["runs", "--reverse"], "--reverse"),
        (["tasks", "run-1", "--approach", "2"], "--approach"),
        (["tasks", "run-1", "--all"], "--all"),
    ],
)
def test_an_option_that_needs_the_real_engine_is_refused_by_name(tmp_path, capsys, argv, option) -> None:
    with Scripted(lambda path, headers: (answer(b"{}"), False)) as server:
        assert cli.main(argv, environment(tmp_path, server.url)) == failure.USAGE
    assert f"{option} is not offered: it needs the real engine" in capsys.readouterr().err
    assert server.asked == []


# --- a terminal ----------------------------------------------------------------------------------------


# ESC and BEL, a return that overwrites, DEL, the C1 control sequence introducer as a character
HOSTILE = "a\x1b[2J\x07\rb\x7f\x9b31m\tc"
SHOWN = "a\\x1b[2J\\x07\\x0db\\x7f\\x9b31m\tc"
# the same in a part of one line, where a newline and a tab would forge the next
FIELD = "a\\x1b[2J\\x07\\x0db\\x7f\\x9b31m\\x09c\\x0aforged"
# and bytes that are no UTF-8, among them an 8-bit terminal's introducer
LOG = HOSTILE.encode() + b"\x9b\xff\n"


def hostile(path: str, headers: dict[str, str]) -> tuple[bytes, bool]:
    asked = urlsplit(path).path.removeprefix("/api/v1/")
    field = HOSTILE + "\nforged"

    def document(said: object) -> tuple[bytes, bool]:
        return answer(json.dumps(said).encode()), True

    if asked == "runs":
        return document({"items": [{"run_id": field, "node": field, "owner_job": field}], "cursor": None})
    if asked == "runs/r":
        return document({"run_id": field, "node": "n", "owner_job": "j"})
    if asked == "runs/r/status":
        return document({"state": field})
    if asked == "runs/r/tasks":
        return document({"tasks": [{"id": "1", "status": "done", "title": field}]})
    if asked == "runs/r/documents":
        return document({"items": [{"name": field, "size": 1}]})
    if asked in ("runs/r/documents/notes.md", "runs/r/artifacts/a"):
        return answer(LOG, "Connection: close"), False
    if asked == "runs/r/artifacts":
        return document({"items": [{"name": field, "size": 1}], "cursor": None})
    if asked == "runs/r/logs":
        return answer(LOG, "X-Log-Start: 0", "X-Log-Next: n", "X-Log-Eof: 1", "X-Log-Size: 1"), True
    if asked == "runs/r/logs/stream":
        # one character in two pieces, as two messages of a long line may hold it
        first, second = LOG[:-6], LOG[-6:]
        said = [
            message("log", {"iteration": 1, "unfinished": True, "base64": base64.b64encode(part).decode()}, "i")
            for part in (first, second)
        ]
        return STREAM + b"".join(said) + message("end", {"epoch": 1, "verdict": "succeeded"}), False
    if asked == "runs/r/cost":
        return document({"items": [{"number": 1, "usage": {field: 1}}], "total": {field: 1}})
    if asked == "runs/r/iterations":
        return document({"items": [{"number": 1, "note": field}], "cursor": None})
    if asked == "events":
        return document({"items": [{"epoch": 1, "seq": 1, "content": field}], "cursor": None})
    if asked == "nodes":
        return document({"items": [{"node": field, "eligible": True}]})
    if asked == "audit":
        return document({"items": [{"number": 1, "target": field}], "cursor": None})
    raise AssertionError(path)


def on_a_terminal(env: dict[str, str], *argv: str) -> bytes:
    """What the client writes to a pty, which passes every byte on as it is."""
    master, slave = pty.openpty()
    tty.setraw(slave)
    try:
        process = subprocess.Popen(
            [*CLIENT, *argv], cwd=REPOSITORY, env=env, stdin=subprocess.DEVNULL, stdout=slave,
            stderr=subprocess.PIPE,
        )
    finally:
        os.close(slave)
    read = io.BytesIO()
    try:
        with contextlib.suppress(OSError):  # the pty's end, once the client has closed it
            while data := os.read(master, 1 << 16):
                read.write(data)
        _, err = process.communicate(timeout=wait_bound())
        assert process.returncode == failure.DONE, err
    finally:
        os.close(master)
        process.kill()
    return read.getvalue()


def piped(env: dict[str, str], *argv: str) -> bytes:
    done = subprocess.run(
        [*CLIENT, *argv], cwd=REPOSITORY, env=env, capture_output=True, timeout=wait_bound(), check=False
    )
    assert done.returncode == failure.DONE, done.stderr
    return done.stdout


VERBS = [
    ["runs"], ["status", "r"], ["tasks", "r"], ["docs", "r"], ["docs", "r", "notes.md"], ["cost", "r"],
    ["logs", "r"], ["logs", "r", "--tail", "1"], ["logs", "r", "--follow"], ["iteration", "r", "1"],
    ["artifacts", "r"], ["artifacts", "r", "show", "a"], ["events", "r"], ["nodes"], ["audit"],
]
# what of these writes a run's bytes, as they are elsewhere than on a terminal
BYTES = [["docs", "r", "notes.md"], ["logs", "r"], ["logs", "r", "--tail", "1"], ["logs", "r", "--follow"],
         ["artifacts", "r", "show", "a"]]
# no control character but the newline that ends a line, and the tab
CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")


@pytest.mark.parametrize("argv", VERBS, ids=[" ".join(argv) for argv in VERBS])
def test_a_terminal_is_sent_no_control_character_of_a_run(tmp_path, argv: list[str]) -> None:
    with Scripted(hostile) as server:
        env = {"HOME": str(tmp_path), "RALPHD_CONTROLLER": server.url, "PATH": "/usr/bin:/bin"}
        shown = on_a_terminal(env, *argv).decode("utf-8")
        assert shown and not CONTROL.findall(shown), repr(shown)
        if argv in BYTES:
            assert f"{SHOWN}\\x9b\\xff\n" in shown
        elif argv[0] in ("runs", "docs", "events", "nodes", "audit", "artifacts", "tasks"):
            assert FIELD in shown and "\nforged" not in shown
        as_json = on_a_terminal(env, *argv, "--json").decode("utf-8")
        assert as_json and not CONTROL.findall(as_json), repr(as_json)
        for line in as_json.splitlines():
            json.loads(line)  # escaped, it is still the document


@pytest.mark.parametrize("argv", BYTES, ids=[" ".join(argv) for argv in BYTES])
def test_raw_and_what_is_no_terminal_get_the_bytes_as_they_are(tmp_path, argv: list[str]) -> None:
    with Scripted(hostile) as server:
        env = {"HOME": str(tmp_path), "RALPHD_CONTROLLER": server.url, "PATH": "/usr/bin:/bin"}
        assert on_a_terminal(env, *argv, "--raw") == LOG
        assert piped(env, *argv) == LOG
