"""A run's artifacts over the API (PRD E.4, E.2, B.4): the paged list, the download with its entity tag
and ranges, a body that is never passed off as whole, and the cut of a download.

The controller, its API, node-a's worker and its launcher are the real ones in this process, the link a
loopback websocket. The controller's clock is the fake one, which times the cuts.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest

from ralphd.dist.protocol import codec, cursors, frames
from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.worker import history, serving
from ralphd.testing.distfake.proxy import of_type
from tests.component.distributed.test_dist_api_gate import revoke, token
from tests.component.distributed.test_dist_history_acceptance import around  # noqa: F401 - a fixture
from tests.component.distributed.test_dist_history_reads import Hung, Reading, reading, world, written  # noqa: F401
from tests.component.distributed.test_dist_history_follow import rewritten
from tests.component.distributed.test_dist_worker_start import node  # noqa: F401 - a fixture
from tests.event_wait import wait_bound, wait_for_event_async

pytestmark = pytest.mark.component

# more than the socket buffers of both ends take, so a client that stops reading stops the download
LARGE = 16 * 1024 * 1024
CONTENT = bytes(range(256)) * 200  # spans several data frames


def put(api_: Reading, name: str, data: bytes = CONTENT) -> Path:
    path = api_.run_dir / "artifacts" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def url(name: str) -> str:
    return f"/api/v1/runs/run-1/artifacts/{quote(name, safe='')}"


def request(api_: Reading, path: str, bearer: str, headers: tuple[str, ...]) -> bytes:
    lines = [f"GET {path} HTTP/1.1", "Host: 127.0.0.1", "Connection: close", f"Authorization: Bearer {bearer}"]
    return "\r\n".join([*lines, *headers, "", ""]).encode("latin-1")


def parsed(head: bytes) -> tuple[int, dict[str, str]]:
    status, *lines = head.decode("latin-1").split("\r\n")
    headers = {name.lower(): value.strip() for name, _, value in (line.partition(":") for line in lines)}
    return int(status.split()[1]), headers


async def download(api_: Reading, name: str, *headers: str) -> tuple[int, dict[str, str], bytes]:
    """One download, and what came until the server closed the connection."""
    reader, writer = await asyncio.open_connection("127.0.0.1", api_.port)
    try:
        writer.write(request(api_, url(name), api_.bearer, headers))
        read = await asyncio.wait_for(reader.read(), wait_bound())
    finally:
        writer.close()
    head, _, body = read.partition(b"\r\n\r\n")
    return (*parsed(head), body)


async def whole(api_: Reading, name: str, *headers: str) -> tuple[int, dict[str, str], bytes]:
    status, said, body = await download(api_, name, *headers)
    assert int(said["content-length"]) == len(body), (status, said)
    return status, said, body


async def cut_short(api_: Reading, name: str, *headers: str) -> None:
    status, said, body = await download(api_, name, *headers)
    assert status in (200, 206) and len(body) < int(said["content-length"])
    await api_.freed()


# --- the list ------------------------------------------------------------------------------------------


async def listed(api_: Reading, query: str = "") -> dict[str, Any]:
    status, headers, body = await api_.get(f"artifacts{query}")
    assert status == 200, body
    assert headers["content-type"] == "application/json"
    return codec.decode(body)


async def test_the_list_is_paged_in_the_order_of_the_names(world, node) -> None:
    async with reading(world, node) as api_:
        written(node)
        for name in ("b.txt", "a/z", "a/b/c", "z é.bin"):
            put(api_, name, name.encode())
        put(api_, "empty", b"")

        whole_list = await listed(api_)
        pages, query = [], "?limit=2"
        while True:
            page = await listed(api_, query)
            pages.append([one["name"] for one in page["items"]])
            if page["cursor"] is None:
                break
            query = f"?limit=2&cursor={page['cursor']}"

        names = ["a/b/c", "a/z", "b.txt", "empty", "report.txt", "z é.bin"]
        assert [one["name"] for one in whole_list["items"]] == names and whole_list["cursor"] is None
        assert {one["name"]: one["size"] for one in whole_list["items"]}["a/b/c"] == 5
        assert pages == [names[0:2], names[2:4], names[4:6]]
        await api_.freed()


async def test_the_list_holds_no_name_that_a_download_refuses(world, node) -> None:
    async with reading(world, node) as api_:
        written(node)
        artifacts = api_.run_dir / "artifacts"
        (api_.run_dir / "secret").write_bytes(b"secret")
        (artifacts / "out").symlink_to("../secret")
        (artifacts / "up").symlink_to("..")
        (artifacts / "dangling").symlink_to("nowhere")
        (artifacts / "inside").symlink_to("report.txt")
        os.mkfifo(artifacts / "pipe")
        (artifacts / "a\r\nb").write_bytes(b"x")
        os.close(os.open(os.fsencode(artifacts) + b"/\xff", os.O_WRONLY | os.O_CREAT, 0o600))
        for credential in (".creds/token", "github.env", "jenkins.vars", "netrc", ".git-credentials"):
            put(api_, credential, b"secret")

        assert [one["name"] for one in (await listed(api_))["items"]] == ["inside", "report.txt"]
        await api_.freed()


@pytest.mark.parametrize("gone", ["empty", "absent"])
async def test_a_run_with_no_artifact_has_an_empty_list(world, node, gone: str) -> None:
    async with reading(world, node) as api_:
        written(node)
        (api_.run_dir / "artifacts" / "report.txt").unlink(missing_ok=True)
        if gone == "absent":
            (api_.run_dir / "artifacts").rmdir()

        assert await listed(api_) == {"items": [], "cursor": None}


async def test_a_legacy_run_without_artifacts_records_none(world, node) -> None:
    async with reading(world, node) as api_:
        written(node)
        rewritten(node, "a-1", history=False)
        (api_.run_dir / "artifacts" / "report.txt").unlink(missing_ok=True)

        assert await api_.refused("artifacts") == (404, "not_recorded")
        assert await api_.refused("artifacts/report.txt") == (404, "not_recorded")
        put(api_, "kept")
        assert [one["name"] for one in (await listed(api_))["items"]] == ["kept"]


async def test_a_page_that_cannot_be_asked_for(world, node) -> None:
    async with reading(world, node) as api_:
        written(node)
        other = cursors.after_artifact("run-2", "a")

        for query, reason in (("limit=0", "bad_limit"), ("limit=501", "bad_limit"), ("cursor=no", "bad_cursor"),
                              (f"cursor={other}", "bad_cursor")):
            assert await api_.refused(f"artifacts?{query}") == (400, reason), query


# --- one download --------------------------------------------------------------------------------------


async def test_a_download_is_an_attachment_with_a_length_and_a_tag(world, node) -> None:
    async with reading(world, node) as api_:
        written(node)
        put(api_, "dir/page.html")

        status, headers, body = await whole(api_, "dir/page.html")

        assert (status, body) == (200, CONTENT)
        assert headers["content-type"] == "application/octet-stream"
        assert headers["content-disposition"] == "attachment; filename=\"page.html\"; filename*=UTF-8''page.html"
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["accept-ranges"] == "bytes"
        assert headers["etag"].startswith('"') and "content-range" not in headers
        assert (await whole(api_, "dir/page.html"))[1]["etag"] == headers["etag"]
        await api_.freed()


async def test_the_tag_changes_when_the_file_is_replaced_or_written(world, node) -> None:
    async with reading(world, node) as api_:
        written(node)
        path = put(api_, "a")

        async def tag() -> str:
            return (await whole(api_, "a"))[1]["etag"]

        first = await tag()
        new = api_.run_dir / "new"
        new.write_bytes(CONTENT)
        new.replace(path)
        replaced = await tag()
        before = path.stat().st_ctime_ns
        while path.stat().st_ctime_ns == before:  # the same length, in place: only its times say so
            path.write_bytes(CONTENT[::-1])

        assert len({first, replaced, await tag()}) == 3


async def test_a_name_is_percent_encoded_in_its_header(world, node) -> None:
    async with reading(world, node) as api_:
        written(node)
        put(api_, 'a"; b\\é%.txt', b"x")

        _, headers, body = await whole(api_, 'a"; b\\é%.txt')

        assert body == b"x"
        assert headers["content-disposition"] == (
            "attachment; filename=\"a_; b___.txt\"; filename*=UTF-8''a%22%3B%20b%5C%C3%A9%25.txt"
        )


@pytest.mark.parametrize("name", [
    "", "..", "../status.json", "a/../report.txt", "./report.txt", "a//b", "/etc/passwd", "report.txt\0",
    "a\r\nSet-Cookie: x", "a\x1b[2J", "a\x7f", "a\x85", "out", "up/status.json", "nothing", "a", "github.env",
    ".creds/token", "x" * 5000,
])
async def test_a_name_that_is_no_artifact_is_not_found(world, node, name: str) -> None:
    async with reading(world, node) as api_:
        written(node)
        artifacts = api_.run_dir / "artifacts"
        (artifacts / "out").symlink_to("../status.json")
        (artifacts / "up").symlink_to("..")
        put(api_, "a/b")
        put(api_, "github.env")
        put(api_, ".creds/token")
        for control in ("a\r\nSet-Cookie: x", "a\x1b[2J", "a\x7f", "a\x85"):
            put(api_, control)  # there, and still refused

        status, headers, body = await download(api_, name)

        assert (status, codec.decode(body)["reason"]) == (404, "not_found")
        assert "content-disposition" not in headers and "set-cookie" not in headers
        await api_.freed()


SIZE = len(CONTENT)


@pytest.mark.parametrize(("asked", "start", "end"), [
    ("bytes=0-0", 0, 1),
    ("bytes=5-9", 5, 10),
    ("bytes=100-40099", 100, 40_100),
    ("bytes=5-", 5, SIZE),
    ("bytes=-5", SIZE - 5, SIZE),
    (f"bytes=-{SIZE + 9}", 0, SIZE),
    (f"bytes=0-{10**30}", 0, SIZE),
    (f"Bytes={SIZE - 1}-{SIZE}", SIZE - 1, SIZE),
    pytest.param(f"bytes={'0' * 20}5-9", 5, 10, id="zeros_before_the_first"),
    pytest.param(f"bytes=5-{'0' * 5000}9", 5, 10, id="zeros_before_the_last"),
    pytest.param(f"bytes=-{'0' * 20}5", SIZE - 5, SIZE, id="zeros_before_a_suffix"),
    pytest.param(f"bytes={'0' * 30}-{'0' * 30}", 0, 1, id="zeros_alone"),
    pytest.param(f"bytes=5-{'9' * 5000}", 5, SIZE, id="a_last_of_5000_digits"),
    pytest.param(f"bytes=-{'9' * 5000}", 0, SIZE, id="a_suffix_of_5000_digits"),
])
async def test_one_range_is_answered_as_that_part(world, node, asked: str, start: int, end: int) -> None:
    async with reading(world, node) as api_:
        written(node)
        put(api_, "a")

        status, headers, body = await whole(api_, "a", f"Range: {asked}")

        assert (status, body) == (206, CONTENT[start:end])
        assert headers["content-range"] == f"bytes {start}-{end - 1}/{SIZE}"
        assert headers["accept-ranges"] == "bytes"
        await api_.freed()


@pytest.mark.parametrize("asked", [
    "bytes=0-1,3-4", "bytes=9-5", "bytes=-", "bytes=a-b", "items=0-1", "bytes 0-1", "bytes=0-1,",
    "bytes=0009-5", f"bytes={10**30 + 1}-{10**30}",
])
async def test_several_ranges_and_what_is_none_get_the_whole_file(world, node, asked: str) -> None:
    async with reading(world, node) as api_:
        written(node)
        put(api_, "a")

        status, headers, body = await whole(api_, "a", f"Range: {asked}")

        assert (status, body) == (200, CONTENT) and "content-range" not in headers


async def test_two_range_headers_get_the_whole_file(world, node) -> None:
    async with reading(world, node) as api_:
        written(node)
        put(api_, "a")

        assert (await whole(api_, "a", "Range: bytes=0-1", "Range: bytes=3-4"))[0] == 200


@pytest.mark.parametrize(("content", "asked"), [
    (CONTENT, f"bytes={SIZE}-"), (CONTENT, f"bytes={SIZE + 5}-{SIZE + 9}"), (CONTENT, "bytes=-0"), (b"", "bytes=0-"),
    (b"", "bytes=-5"), (CONTENT, f"bytes={10**30}-{10**30 + 1}"), (CONTENT, "bytes=-" + "0" * 30),
])
async def test_a_range_with_no_byte_of_the_file_is_416(world, node, content: bytes, asked: str) -> None:
    async with reading(world, node) as api_:
        written(node)
        put(api_, "a", content)

        status, headers, body = await whole(api_, "a", f"Range: {asked}")

        assert status == 416 and headers["content-range"] == f"bytes */{len(content)}"
        assert codec.decode(body) == {"ok": False, "status": 416, "reason": "range_not_satisfiable"}
        await api_.freed()


async def test_an_empty_file_is_downloaded_whole(world, node) -> None:
    async with reading(world, node) as api_:
        written(node)
        put(api_, "a", b"")

        status, said, body = await whole(api_, "a")

        assert (status, body, said["content-length"]) == (200, b"", "0") and said["etag"]


async def test_if_range_gives_the_part_only_for_the_file_s_own_tag(world, node) -> None:
    async with reading(world, node) as api_:
        written(node)
        path = put(api_, "a")
        tag = (await whole(api_, "a"))[1]["etag"]
        part = "Range: bytes=5-9"

        assert (await whole(api_, "a", part, f"If-Range: {tag}"))[::2] == (206, CONTENT[5:10])
        for other in (f"W/{tag}", '"0"', "Sun, 06 Nov 1994 08:49:37 GMT", "x" * 100):
            assert (await whole(api_, "a", part, f"If-Range: {other}"))[::2] == (200, CONTENT), other
        assert (await whole(api_, "a", part, f"If-Range: {tag}", f"If-Range: {tag}"))[0] == 200
        assert (await whole(api_, "a", f"Range: bytes={SIZE}-", 'If-Range: "0"'))[0] == 200
        new = api_.run_dir / "new"  # replaced by one of equal length between two parts
        new.write_bytes(CONTENT[::-1])
        new.replace(path)
        assert (await whole(api_, "a", part, f"If-Range: {tag}"))[::2] == (200, CONTENT[::-1])


# --- a body that is not whole is never passed off as one -----------------------------------------------


def _replace(path: Path) -> None:
    new = path.with_name("new")
    new.write_bytes(path.read_bytes())
    new.replace(path)


def _change(path: Path) -> None:
    with path.open("ab") as file:
        file.write(b"more")


def _shrink(path: Path) -> None:
    os.truncate(path, 1)


@pytest.mark.parametrize("how", [_replace, _change, _shrink], ids=["replaced", "changed", "shrunk"])
@pytest.mark.parametrize("what", ["whole", "a_range", "empty"])
async def test_a_file_that_changes_during_the_transfer_drops_the_client(
    world, node, monkeypatch, what: str, how
) -> None:
    if what == "empty" and how is _shrink:
        how = os.unlink  # an empty file cannot shrink: it goes
    async with reading(world, node) as api_:
        written(node)
        path = put(api_, "a", b"" if what == "empty" else CONTENT)
        check = history.Artifact.check

        def meanwhile(body):
            how(path)
            check(body)

        monkeypatch.setattr(history.Artifact, "check", meanwhile)

        await cut_short(api_, "a", *(("Range: bytes=5-40000",) if what == "a_range" else ()))


@pytest.mark.parametrize("off", [1, -1], ids=["more_announced", "less_announced"])
@pytest.mark.parametrize("headers", [(), ("Range: bytes=5-40000",)], ids=["whole", "a_range"])
async def test_a_length_other_than_the_head_s_drops_the_client(
    world, node, monkeypatch, headers: tuple[str, ...], off: int
) -> None:
    async with reading(world, node) as api_:
        written(node)
        put(api_, "a")
        head = serving.ServedCall.head

        def other(call, length, about):
            if about["partial"]:  # the headers agree with the length it claims
                return head(call, length + off, about)
            return head(call, length + off, {**about, "size": about["size"] + off})

        monkeypatch.setattr(serving.ServedCall, "head", other)

        await cut_short(api_, "a", *headers)


@pytest.mark.parametrize("what", ["whole", "a_range", "empty"])
async def test_a_link_lost_before_the_worker_s_end_drops_the_client(world, node, around, what: str) -> None:
    async with around() as api_:
        written(node)
        put(api_, "a", b"" if what == "empty" else CONTENT)
        api_.proxy.set_mode("drop", sender=frames.WORKER, match=of_type("end"))
        headers = ("Range: bytes=5-40000",) if what == "a_range" else ()
        read = asyncio.ensure_future(download(api_, "a", *headers))
        await wait_for_event_async(
            lambda: any(of_type("end")(one.data) for one in api_.proxy.lost) or None, what="the lost end"
        )
        assert not read.done()

        await api_.cut()
        status, said, body = await read

        if what == "empty":  # the answer itself waited: it is the refusal of a call whose link is lost
            assert (status, body) == (200, b"") and said["content-length"] == "1"
        else:
            assert status in (200, 206) and len(body) < int(said["content-length"])
        await wait_for_event_async(
            lambda: not world.controller.clients.count or None, what="the client's place to be free"
        )


# --- the cut of a download -----------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def stopped(api_: Reading, bearer: str):
    """A download of a large file whose client has read the head and reads no more, once the controller
    finds its socket full. Gives a function that reads on until the connection is over: how much of the
    body came in all."""
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
    sock.setblocking(False)
    await asyncio.get_running_loop().sock_connect(sock, ("127.0.0.1", api_.port))
    reader, writer = await asyncio.open_connection(sock=sock)
    try:
        writer.write(request(api_, url("large"), bearer, ()))
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), wait_bound())
        status, headers = parsed(head.removesuffix(b"\r\n\r\n"))
        assert (status, int(headers["content-length"])) == (200, LARGE)
        account = api_.link.credit
        await wait_for_event_async(
            lambda: any(not one.taking for one in account._charges) or None, what="the client's socket to be full"
        )

        async def rest() -> int:
            came = 0
            with contextlib.suppress(ConnectionResetError):
                while more := await asyncio.wait_for(reader.read(1 << 20), wait_bound()):
                    came += len(more)
            return came

        yield rest
    finally:
        writer.close()


@pytest.mark.parametrize("end", ["revocation", "expiry"])
async def test_a_paced_download_is_cut_when_its_token_ends(world, node, end: str) -> None:
    async with reading(world, node) as api_:
        written(node)
        put(api_, "large", bytes(LARGE))
        clock = world.controller.clock
        if end == "expiry":  # minted so that its one day ends three seconds from now
            clock._epoch -= 86_400 - 3
        bearer = token(world, "viewer")
        if end == "expiry":
            clock._epoch += 86_400 - 3
        link = api_.link

        async with stopped(api_, bearer) as rest:
            clock.advance(2)  # looked at, and it still holds
            assert link.credit.taken_places == 1
            if end == "revocation":
                revoke(world, bearer)
            clock.advance(3)

            await api_.freed()  # with nothing read by the client
            assert await rest() < LARGE
        assert api_.link is link and world.eligible()


async def test_a_token_that_ends_before_the_head_is_refused_and_the_call_given_up(world, node, monkeypatch) -> None:
    async with reading(world, node) as api_:
        written(node)
        held = Hung(monkeypatch)
        asked = asyncio.ensure_future(download(api_, "report.txt"))
        await wait_for_event_async(lambda: held.entered or None, what="the worker's read of the head")

        revoke(world, api_.bearer)
        world.controller.clock.advance(2)
        status, _, body = await asked
        held.release()

        assert (status, codec.decode(body)["reason"]) == (401, "revoked")
        await api_.freed()


async def test_a_download_whose_client_takes_nothing_for_the_stall_time_is_cut(world, node) -> None:
    async with reading(world, node) as api_:
        written(node)
        put(api_, "large", bytes(LARGE))
        world.controller.download_stall = 7
        clock = world.controller.clock
        link = api_.link

        async with stopped(api_, api_.bearer) as rest:
            clock.advance(6)
            assert link.credit.taken_places == 1
            clock.advance(1)

            await api_.freed()
            assert await rest() < LARGE
        assert api_.link is link and world.eligible()


async def test_a_download_that_goes_on_being_taken_outlasts_the_stall_time(world, node) -> None:
    async with reading(world, node) as api_:
        written(node)
        put(api_, "large", bytes(LARGE))
        world.controller.download_stall = 7
        clock = world.controller.clock

        async with stopped(api_, api_.bearer) as rest:
            clock.advance(6)
            [charge] = api_.link.credit._charges
            reading_on = asyncio.ensure_future(rest())
            await wait_for_event_async(lambda: charge.taking or reading_on.done() or None, what="progress")
            clock.advance(1)

            assert await reading_on == LARGE
        await api_.freed()
