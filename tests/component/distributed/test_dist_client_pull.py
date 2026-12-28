"""``artifacts pull`` and ``show`` (PRD G.1, E.4): a file is put under its name only whole and of one
version.

The client runs in a thread of the test over a home of its own. The first cases ask the real controller,
with node-a's worker linked to it through the fault proxy and a TCP tap in front of the API: a download cut
after the last binary frame and before the worker's ``end``, a file replaced between two parts, an empty
file. The others ask a server of the test that answers as scripted, for what a controller never sends:
each fault of a ``206``, and names that would leave the destination.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import socket
import socketserver
import ssl
import struct
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.client import cli, connection, failure, pull
from ralphd.dist.protocol import frames
from ralphd.testing.distfake.clock import FakeClock
from ralphd.testing.distfake.proxy import FrameProxy, of_type
from ralphd.testing.distfake.relay import FrameRelay
from tests.component.distributed.test_dist_api_gate import listening, token
from tests.component.distributed.test_dist_history_reads import world, written  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_tls import certificates  # noqa: F401 - fixtures
from tests.component.distributed.test_dist_worker_start import node  # noqa: F401 - a fixture
from tests.event_wait import scaled, wait_bound, wait_for_event_async

pytestmark = pytest.mark.component


# --- what the client's tests share -------------------------------------------------------------------


class Tap:
    """A TCP forwarder in front of the API: it keeps what each connection sends and gets, and cuts one
    where the test says."""

    def __init__(self, port_of: Callable[[], int], host: str = "127.0.0.1") -> None:
        self.port_of = port_of
        self.host = host  # where the API listens
        self.port = 0
        self.sent: list[bytearray] = []  # by connection
        self.got: list[bytearray] = []
        self.cut_at: int | None = None  # the next connection that gets more than this is cut there
        self.at_cut: Callable[[], None] = lambda: None
        self.cuts = 0
        self._open: set[asyncio.StreamWriter] = set()

    async def __aenter__(self) -> Tap:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._server.close()
        self.cut()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def cut(self) -> None:
        """Close every connection there is."""
        for writer in list(self._open):
            writer.transport.abort()
        self._open.clear()

    async def _accept(self, client_read: asyncio.StreamReader, client_write: asyncio.StreamWriter) -> None:
        try:
            server_read, server_write = await asyncio.open_connection(self.host, self.port_of())
        except OSError:
            client_write.close()  # the controller is away
            return
        sent, got = bytearray(), bytearray()
        self.sent.append(sent)
        self.got.append(got)
        ends = (client_write, server_write)
        self._open.update(ends)

        async def pipe(reader, writer, kept: bytearray, answer: bool) -> None:
            with contextlib.suppress(ConnectionError, OSError):
                while data := await reader.read(1 << 16):
                    if answer and self.cut_at is not None and len(kept) + len(data) > self.cut_at:
                        data, self.cut_at = data[: self.cut_at - len(kept)], None
                        kept += data
                        writer.write(data)
                        await writer.drain()
                        self.cuts += 1
                        self.at_cut()
                        break
                    kept += data
                    writer.write(data)
                    await writer.drain()
            for end in ends:
                end.close()

        await asyncio.gather(
            pipe(client_read, server_write, sent, False), pipe(server_read, client_write, got, True)
        )

    def asked(self) -> list[dict[str, str]]:
        """The head of each request, its names in lower case and its request line under ``""``."""
        heads = []
        for sent in self.sent:
            for head in bytes(sent).decode("latin-1").split("\r\n\r\n")[:-1]:
                first, *lines = head.split("\r\n")
                named = (line.partition(":") for line in lines)
                heads.append({"": first} | {name.lower(): value.strip() for name, _, value in named})
        return heads

    def statuses(self) -> list[int]:
        return [int(found) for got in self.got for found in re.findall(rb"HTTP/1\.1 (\d{3}) ", bytes(got))]


class Scripted:
    """A server of the test on loopback: `script` gives the bytes that answer each request, at once or in
    pieces, by its path and headers, and whether the connection stays open for another."""

    def __init__(
        self,
        script: Callable[[str, dict[str, str]], tuple[bytes | Iterator[bytes], bool]],
        *,
        tls: ssl.SSLContext | None = None,
    ) -> None:
        self.script = script
        self.tls = tls
        self.connections: list[socket.socket] = []  # as they are read and written
        self.asked: list[tuple[str, dict[str, str]]] = []
        self.sent: list[tuple[str, bytes]] = []  # each request's method and body
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            timeout = wait_bound()

            def setup(self) -> None:
                if outer.tls is not None:
                    self.request.settimeout(self.timeout)
                    self.request = outer.tls.wrap_socket(self.request, server_side=True)
                super().setup()
                outer.connections.append(self.request)

            def finish(self) -> None:
                super().finish()
                if outer.tls is not None:  # `socketserver` closes the socket that the handshake took over
                    with contextlib.suppress(OSError):  # no closing message of TLS goes before this
                        self.request.shutdown(socket.SHUT_WR)
                    self.request.close()

            def handle(self) -> None:
                while first := self.rfile.readline():
                    headers = {}
                    while (line := self.rfile.readline().decode("latin-1").strip()):
                        name, _, value = line.partition(":")
                        headers[name.lower()] = value.strip()
                    method, path, _ = first.decode("latin-1").split()
                    outer.sent.append((method, self.rfile.read(int(headers.get("content-length", 0)))))
                    outer.asked.append((path, headers))
                    answer, stays = outer.script(path, headers)
                    with contextlib.suppress(ConnectionError):
                        for piece in [answer] if isinstance(answer, bytes) else answer:
                            self.wfile.write(piece)
                    if not stays:
                        return

        self._server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True

    def __enter__(self) -> Scripted:
        self._thread = threading.Thread(target=self._server.serve_forever, args=(0.02,), daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(wait_bound())

    @property
    def url(self) -> str:
        scheme = "http" if self.tls is None else "https"
        return f"{scheme}://127.0.0.1:{self._server.server_address[1]}"


def head(status: str, *lines: str) -> bytes:
    return "".join(f"{line}\r\n" for line in (f"HTTP/1.1 {status}", *lines, "")).encode("latin-1")


def answer(body: bytes, *lines: str, status: str = "200 OK") -> bytes:
    return head(status, f"Content-Length: {len(body)}", *lines) + body


def environment(home: Path, url: str, bearer: str | None = None) -> dict[str, str]:
    env = {"HOME": str(home), "RALPHD_CONTROLLER": url}
    return env if bearer is None else env | {"RALPHD_TOKEN": bearer}


def left_under(root: Path) -> list[str]:
    """Every file and link below `root`, by its name there."""
    return sorted(
        str(path.relative_to(root)) for path in root.rglob("*") if path.is_symlink() or not path.is_dir()
    )


# --- the real controller ------------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def stack(world, node):  # noqa: F811
    """The controller with its API, node-a's worker linked to it through the fault proxy, run-1's history
    written, and the tap in front of the API."""
    proxy = FrameProxy(clock=FakeClock())
    async with node.launching(), world.listening() as url, FrameRelay(proxy, url, name="node-a") as relay:
        await node.take_assignments()
        written(node)
        async with node.running(relay.url), listening(world) as port, Tap(lambda: port) as tap:
            await world.welcomed()
            await wait_for_event_async(lambda: node.clock.armed_in(1000) or None, what="the heartbeat timer")
            yield proxy, tap, node.run_root / "run-1" / "artifacts"


async def pulled(node, env: dict[str, str], destination: Path, meanwhile=lambda: None) -> int:  # noqa: F811
    """The exit code of a pull of run-1, `node`'s clock moved on so that a link that was cut comes back."""
    task = asyncio.create_task(
        asyncio.to_thread(cli.main, ["artifacts", "run-1", "pull", str(destination)], env)
    )

    def look():
        meanwhile()
        node.clock.advance(1)
        return task.done() or None

    await wait_for_event_async(look, what="the pull to end")
    return task.result()


def content(name: str, size: int) -> bytes:
    return (hashlib.shake_256(name.encode()).digest(size)) if size else b""


@pytest.mark.parametrize("size", [0, 3 * frames.MAX_DATA_BYTES + 17])
async def test_a_cut_after_the_last_data_frame_and_before_the_end_is_resumed(
    world, node, tmp_path, size  # noqa: F811
) -> None:
    async with stack(world, node) as (proxy, tap, artifacts):
        (artifacts / "report.txt").write_bytes(content("cut", size))
        ends: list[bytes | str] = []

        def the_download_s(data) -> bool:  # the first `end` is the list's
            if of_type("end")(data):
                ends.append(data)
            return len(ends) == 2

        proxy.set_mode("drop", sender=frames.WORKER, match=the_download_s, count=1)
        cut = []

        def meanwhile() -> None:
            if not cut and any(of_type("end")(one.data) for one in proxy.lost):
                proxy.set_mode("cut", name="node-a")
                proxy.set_mode("pass", name="node-a")
                cut.append(True)

        env = environment(tmp_path, tap.url, token(world, "viewer"))
        assert await pulled(node, env, tmp_path / "out", meanwhile) == failure.DONE
    assert cut
    assert left_under(tmp_path / "out") == ["report.txt"]
    assert (tmp_path / "out" / "report.txt").read_bytes() == content("cut", size)
    downloads = [one for one in tap.asked() if "/artifacts/report.txt " in one[""]]
    assert len(downloads) > 1
    if size:  # all but the last byte had come: that byte was asked for, of that version
        assert downloads[1]["range"] == f"bytes={size - 1}-"
        assert downloads[1]["if-range"].startswith('"')
        assert 206 in tap.statuses()
    else:  # nothing of an empty file's answer comes before the `end`: it is asked for whole again
        assert not any("range" in one for one in downloads)


@pytest.mark.parametrize("replaced", [False, True], ids=["the same file", "another of equal length"])
async def test_a_download_cut_between_two_parts_is_whole_and_of_one_version(
    world, node, tmp_path, replaced  # noqa: F811
) -> None:
    size = 4 * frames.MAX_DATA_BYTES
    first, second = content("first", size), content("second", size)
    async with stack(world, node) as (_, tap, artifacts):
        (artifacts / "report.txt").unlink()
        (artifacts / "big.bin").write_bytes(first)

        def replace() -> None:
            if replaced:
                (artifacts / ".new").write_bytes(second)
                os.replace(artifacts / ".new", artifacts / "big.bin")

        tap.at_cut = replace
        tap.cut_at = 2 * frames.MAX_DATA_BYTES  # past the list, in the middle of the file
        env = environment(tmp_path, tap.url, token(world, "viewer"))
        assert await pulled(node, env, tmp_path / "out") == failure.DONE
    assert tap.cuts == 1
    assert left_under(tmp_path / "out") == ["big.bin"]
    assert (tmp_path / "out" / "big.bin").read_bytes() == (second if replaced else first)
    resumed = [one for one in tap.asked() if "range" in one]
    assert len(resumed) == 1
    assert re.match(r"bytes=[1-9][0-9]*-\Z", resumed[0]["range"])
    assert resumed[0]["if-range"].startswith('"')
    assert tap.statuses()[-1] == (200 if replaced else 206)


async def test_an_empty_file_and_a_tree_are_pulled_and_shown(world, node, tmp_path, capsysbinary) -> None:  # noqa: F811
    async with stack(world, node) as (_, tap, artifacts):
        (artifacts / "empty").write_bytes(b"")
        (artifacts / "a b" / "c#?%").mkdir(parents=True)
        (artifacts / "a b" / "c#?%" / "d é").write_bytes(b"deep\x00\x1b\n")
        env = environment(tmp_path, tap.url, token(world, "viewer"))
        assert await pulled(node, env, tmp_path / "out") == failure.DONE
        capsysbinary.readouterr()
        run = lambda *argv: asyncio.to_thread(cli.main, ["artifacts", "run-1", *argv], env)  # noqa: E731
        assert await run("show", "a b/c#?%/d é") == failure.DONE
        assert capsysbinary.readouterr().out == b"deep\x00\x1b\n"
        assert await run("show", "empty") == failure.DONE
        assert capsysbinary.readouterr().out == b""
        assert await run("show", "a b/c#?%/d é", "--json") == failure.DONE
        assert json.loads(capsysbinary.readouterr().out) == {"name": "a b/c#?%/d é", "text": "deep\x00\x1b\n"}
        assert await run("show", "none") == failure.REFUSED
    assert left_under(tmp_path / "out") == ["a b/c#?%/d é", "empty", "report.txt"]
    assert (tmp_path / "out" / "empty").read_bytes() == b""
    assert (tmp_path / "out" / "a b" / "c#?%" / "d é").read_bytes() == b"deep\x00\x1b\n"


# --- a scripted server --------------------------------------------------------------------------------


BODY = b"0123456789"
ETAG = 'ETag: "v1"'


def listing(*names: str) -> bytes:
    return answer(json.dumps({"items": [{"name": name, "size": 10} for name in names], "cursor": None}).encode())


def part(*lines: str, body: bytes, tags: tuple[str, ...] = (ETAG,)) -> bytes:
    return head("206 Partial Content", *tags, "Connection: close", *lines) + body


def of_another_version(*tags: str) -> bytes:
    """The range that was asked for, well formed, of bytes that are not the version `"v1"`."""
    return part("Content-Length: 6", WHOLE, body=b"z" * 6, tags=tags)


def cut_then(second: bytes) -> Callable[[str, dict[str, str]], tuple[bytes, bool]]:
    """The list of one artifact, its first download cut after four bytes, and `second` to the resume."""

    def script(path: str, headers: dict[str, str]) -> tuple[bytes, bool]:
        if path.startswith("/api/v1/runs/run-1/artifacts?"):
            return listing("a.bin"), True
        if "range" not in headers:
            return head("200 OK", ETAG, "Content-Length: 10", "Connection: close") + BODY[:4], False
        return second, False

    return script


WHOLE = "Content-Range: bytes 4-9/10"
CHUNKED = "Transfer-Encoding: chunked"
FAULTS = {
    "no Content-Range": part("Content-Length: 6", body=BODY[4:]),
    "a malformed Content-Range": part("Content-Length: 6", "Content-Range: bytes 4-9", body=BODY[4:]),
    "another start": part("Content-Length: 7", "Content-Range: bytes 3-9/10", body=BODY[3:]),
    "another total": part("Content-Length: 6", "Content-Range: bytes 4-9/11", body=BODY[4:]),
    "a Content-Length that contradicts the range": part("Content-Length: 5", WHOLE, body=BODY[4:9]),
    "a body shorter than the range": part("Content-Length: 6", WHOLE, body=BODY[4:7]),
    "a body longer than the range": part("Content-Length: 6", WHOLE, body=BODY[4:] + b"more"),
    "another end, of a length that is not said": part("Content-Length: 5", "Content-Range: bytes 4-8/*", body=BODY[4:9]),
    "no length, and a body shorter than the range": part(WHOLE, body=BODY[4:7]),
    "chunks that end before the range does": part(CHUNKED, WHOLE, body=b"3\r\n456\r\n0\r\n\r\n"),
    "chunks that are cut": part(CHUNKED, WHOLE, body=b"6\r\n456"),
    "chunks without the one that ends them": part(CHUNKED, WHOLE, body=b"6\r\n456789\r\n"),
    "chunks that are cut right after the bytes": part(CHUNKED, WHOLE, body=b"6\r\n456789"),
    "chunks that are cut within the last size": part(CHUNKED, WHOLE, body=b"6\r\n456789\r\n0"),
    "chunks without the line that ends them": part(CHUNKED, WHOLE, body=b"6\r\n456789\r\n0\r\n"),
    "chunks that are cut in the trailers": part(CHUNKED, WHOLE, body=b"6\r\n456789\r\n0\r\nX-Told: aft"),
    "a chunk longer than its size": part(CHUNKED, WHOLE, body=b"5\r\n456789\r\n0\r\n\r\n"),
    "a chunk whose size is not a hexadecimal number": part(CHUNKED, WHOLE, body=b"0x6\r\n456789\r\n0\r\n\r\n"),
    "a last chunk whose size is none": part(CHUNKED, WHOLE, body=b"6\r\n456789\r\n-\r\n\r\n"),
    "chunks that end with another version's tag": part(
        CHUNKED, WHOLE, body=b'6\r\nzzzzzz\r\n0\r\nETag: "v2"\r\n\r\n'
    ),
    "trailers without an end": part(CHUNKED, WHOLE, body=b"6\r\n456789\r\n0\r\n" + b"X-Told: more\r\n" * 200),
    "chunks that go on after the range": part(CHUNKED, WHOLE, body=b"6\r\n456789\r\n4\r\nmore\r\n0\r\n\r\n"),
    "chunks and a Content-Length": part(CHUNKED, "Content-Length: 6", WHOLE, body=b"6\r\n456789\r\n0\r\n\r\n"),
    "another coding": part("Transfer-Encoding: gzip, chunked", WHOLE, body=BODY[4:]),
    "another coding and a Content-Length": part(
        "Transfer-Encoding: gzip", "Content-Length: 6", WHOLE, body=BODY[4:]
    ),
    "chunks of another version": part(
        CHUNKED, WHOLE, body=b"6\r\nzzzzzz\r\n0\r\n\r\n", tags=('ETag: "v2"',)
    ),
    "another version's tag": of_another_version('ETag: "v2"'),
    "another version's tag and blanks": of_another_version('ETag: \t"v2" \t'),
    "a tag that differs by a blank within it": of_another_version('ETag: "v1 "'),
    "a tag that differs by case": of_another_version('ETag: "V1"'),
    "no tag": of_another_version(),
    "a weak tag": of_another_version('ETag: W/"v1"'),
    "a tag without quotes": of_another_version("ETag: v1"),
    "the tag, and another one after a line that is no header": part(
        "Content-Length: 6", WHOLE, "no header", 'ETag: "v2"', body=b"z" * 6
    ),
    "a tag that goes on in another line": of_another_version(ETAG, ' , "v2"'),
    "another start, after zeros": part("Content-Length: 7", "Content-Range: bytes 0003-9/10", body=BODY[3:]),
    "a total of more digits than a length has": part(
        "Content-Length: 6", f"Content-Range: bytes 4-9/1{'0' * 5000}", body=BODY[4:]
    ),
    "the tag and another one": of_another_version(ETAG, 'ETag: "v2"'),
    "another tag and the one": of_another_version('ETag: "v2"', ETAG),
}


@pytest.mark.parametrize("fault", FAULTS)
def test_a_206_with_a_fault_ends_the_pull_with_no_file(tmp_path, capsys, fault: str) -> None:
    out = tmp_path / "out"
    with Scripted(cut_then(FAULTS[fault])) as server:
        ended = cli.main(["artifacts", "run-1", "pull", str(out)], environment(tmp_path, server.url))
    assert ended == failure.UNREACHABLE
    assert left_under(out) == []
    assert [headers.get("range") for _, headers in server.asked[1:]] == [None, "bytes=4-"]
    assert server.asked[-1][1]["if-range"] == '"v1"'
    assert "the file is not taken" in capsys.readouterr().err


# each says in its own way what the faults above do not: the rest of the version `"v1"`
RIGHT = {
    "as the controller says it": part("Content-Length: 6", WHOLE, body=BODY[4:]),
    "blanks after the tag": part("Content-Length: 6", WHOLE, body=BODY[4:], tags=(f"{ETAG} \t",)),
    "blanks before the tag": part("Content-Length: 6", WHOLE, body=BODY[4:], tags=('ETag:\t  "v1"',)),
    "no blank before a value": part("Content-Length:6", WHOLE.replace(": ", ":"), body=BODY[4:], tags=('etag:"v1"',)),
    "blanks around the range and the length": part("Content-Length:\t6 \t", f"{WHOLE}\t ", body=BODY[4:]),
    "the unit in capitals": part("Content-Length: 6", "Content-Range: Bytes 4-9/10", body=BODY[4:]),
    "a length that is not said": part("Content-Length: 6", "Content-Range: bytes 4-9/*", body=BODY[4:]),
    "chunks": part(CHUNKED, WHOLE, body=b"2\r\n45\r\n4\r\n6789\r\n0\r\n\r\n"),
    "chunks, and blanks after the coding": part(
        f"{CHUNKED} \t", WHOLE, body=b"2;x=y\r\n45\r\n4\r\n6789\r\n0\r\nX-Told: after\r\n\r\n"
    ),
    "no Content-Length": part(WHOLE, body=BODY[4:]),
    "zeros before the numbers": part(
        f"Content-Length: {'0' * 30}6", f"Content-Range: bytes {4:020}-{9:020}/{10:020}", body=BODY[4:]
    ),
    "more zeros than Python reads as a number": part(
        f"Content-Length: {'0' * 5000}6", f"Content-Range: bytes {'0' * 5000}4-9/10", body=BODY[4:]
    ),
    "values that go on in another line": part(
        "Content-Length:", " 6", "Content-Range: bytes", "\t4-9/10", body=BODY[4:], tags=("ETag:", ' "v1"')
    ),
    "chunks with zeros before their sizes": part(
        CHUNKED, WHOLE, body=b"0" * 40 + b"6 ; x=y\r\n456789\r\n000\r\n\r\n"
    ),
    "chunks that end with the tag again": part(
        CHUNKED, WHOLE, body=b'6\r\n456789\r\n0\r\nX-Told: after\r\nETag:  "v1" \r\n\r\n'
    ),
    "chunk extensions of every form": part(
        CHUNKED, WHOLE, body=b'2;a\t;\tb = c ;d="e;\\"f \xe9"\r\n45\r\n4;g=""\r\n6789\r\n0;h\r\n\r\n'
    ),
    "trailers of every form": part(
        CHUNKED,
        WHOLE,
        body=b"6\r\n456789\r\n0\r\nX-Empty:\r\n!#$%&'*+-.^_`|~: \t\xe9 \x85\r\nX-Told: one\r\n two\r\n\ttwo\r\n\r\n",
    ),
}


@pytest.mark.parametrize("way", RIGHT)
def test_a_206_that_is_what_was_asked_completes_the_file(tmp_path, way: str) -> None:
    """What the faults above differ from."""
    out = tmp_path / "out"
    with Scripted(cut_then(RIGHT[way])) as server:
        assert cli.main(["artifacts", "run-1", "pull", str(out)], environment(tmp_path, server.url)) == 0
    assert (out / "a.bin").read_bytes() == BODY and left_under(out) == ["a.bin"]


# chunk framing that RFC 9112 does not allow, somewhere before the end of the trailers
_SIZE = b"6\r\n456789\r\n0\r\n"
MALFORMED = {
    "empty-extension-on-data-chunk": b"6;\r\n456789\r\n0\r\n\r\n",
    "empty-extension-on-last-chunk": b"6\r\n456789\r\n0;\r\n\r\n",
    "an extension without a name": b"6;=y\r\n456789\r\n0\r\n\r\n",
    "an extension without its value": b"6;x=\r\n456789\r\n0\r\n\r\n",
    "an empty extension after a good one": b"6;x;\r\n456789\r\n0\r\n\r\n",
    "a name that is no token": b"6;a b\r\n456789\r\n0\r\n\r\n",
    "a quoted value without its end": b'6;x="y\r\n456789\r\n0\r\n\r\n',
    "more after a quoted value": b'6;x="y"z\r\n456789\r\n0\r\n\r\n',
    "a control character in an extension": b'6;x="\x00"\r\n456789\r\n0\r\n\r\n',
    "blanks after a size": b"6 \r\n456789\r\n0\r\n\r\n",
    "a size line ended by a line feed alone": b"6\n456789\r\n0\r\n\r\n",
    "a field without a name": _SIZE + b": v\r\n\r\n",
    "a field without a colon": _SIZE + b"nocolon\r\n\r\n",
    "a blank before the colon": _SIZE + b"X : v\r\n\r\n",
    "a field name that is no token": _SIZE + b"X(y): v\r\n\r\n",
    "a line that goes on no field": _SIZE + b" v\r\n\r\n",
    "a mail envelope line": _SIZE + b"From x\r\n\r\n",
    "a nul in a field": _SIZE + b"X: a\x00b\r\n\r\n",
    "a carriage return in a field": _SIZE + b"X: a\rb\r\n\r\n",
    "a field ended by a line feed alone": _SIZE + b"X: a\n\r\n",
}


@pytest.mark.parametrize("existing", [False, True], ids=["new", "existing"])
@pytest.mark.parametrize("wire", MALFORMED)
def test_malformed_chunk_framing_does_not_publish(tmp_path, capsys, existing: bool, wire: str) -> None:
    out = tmp_path / "out"
    if existing:
        out.mkdir()
        (out / "a.bin").write_bytes(b"as it was")
    with Scripted(cut_then(part(CHUNKED, WHOLE, body=MALFORMED[wire]))) as server:
        ended = cli.main(["artifacts", "run-1", "pull", str(out)], environment(tmp_path, server.url))
    assert ended == failure.UNREACHABLE
    assert left_under(out) == (["a.bin"] if existing else [])
    assert not existing or (out / "a.bin").read_bytes() == b"as it was"
    assert server.asked[-1][1]["range"] == "bytes=4-" and server.asked[-1][1]["if-range"] == '"v1"'
    assert "the file is not taken" in capsys.readouterr().err


# all the bytes of a resumed part that is told neither a length nor chunks
UNLENGTHED = part(WHOLE, body=BODY[4:])


def reset(connection: socket.socket) -> None:
    connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    connection.close()


@contextlib.contextmanager
def resumed_part(second: bytes, ends: str, tls: ssl.SSLContext | None = None) -> Iterator[Scripted]:
    """The controller of `cut_then`, whose answer `second` to the resume is ended as `ends` says: by a
    `closed` connection, by none while it `stays` open, by a `reset`, or, over `tls`, by a close that is
    `announced` or not."""
    released = threading.Event()

    def held(connection: socket.socket) -> Iterator[bytes]:
        yield second
        if ends == "stays":
            released.wait(wait_bound())
        elif ends == "reset":
            released.wait(scaled(0.2))  # so that the bytes are read before the reset can drop them
            reset(connection)
        elif ends == "announced":
            with contextlib.suppress(OSError):  # the client closes without a closing message of its own
                connection.unwrap()

    first = cut_then(second)

    def script(path: str, headers: dict[str, str]) -> tuple[bytes | Iterator[bytes], bool]:
        if path == "/api/v1/meta":  # which a context's controller is asked first
            return answer(json.dumps({"controller_id": "0" * 32}).encode()), True
        if "range" not in headers:
            return first(path, headers)
        return held(server.connections[-1]), False

    with Scripted(script, tls=tls) as server:
        try:
            yield server
        finally:
            released.set()


@pytest.fixture
def short_reads(monkeypatch) -> None:
    """A client that waits for each read no longer than a moment."""
    monkeypatch.setitem(connection.Connection.__init__.__kwdefaults__, "timeout", scaled(1.0))


# how a resumed body ends, by its framing: what comes of it, and the ways its connection may then end at
# which it is published. A part is whole only when its own framing proves it: by a length, the bytes alone;
# in chunks, their end and the trailers'; with neither, the clean end of the connection.
ENDS = ("closed", "stays", "reset", "the deadline runs out")
_LENGTH = part("Content-Length: 6", WHOLE, body=b"")
_CHUNKS = part(CHUNKED, WHOLE, body=b"")
BODIES: dict[str, tuple[bytes, tuple[str, ...]]] = {
    "a length, all bytes": (_LENGTH + BODY[4:], ENDS),
    "a length, fewer bytes": (_LENGTH + BODY[4:7], ()),
    "a length, more bytes": (_LENGTH + BODY[4:] + b"more", ()),
    "chunks, whole": (_CHUNKS + b"6\r\n456789\r\n0\r\n\r\n", ENDS),
    "chunks, stopped within a chunk": (_CHUNKS + b"6\r\n456", ()),
    "chunks, stopped before the last one": (_CHUNKS + b"6\r\n456789\r\n", ()),
    "chunks, stopped in the trailers": (_CHUNKS + b"6\r\n456789\r\n0\r\nX-Told: aft", ()),
    "chunks, fewer bytes": (_CHUNKS + b"3\r\n456\r\n0\r\n\r\n", ()),
    "chunks, more bytes": (_CHUNKS + b"6\r\n456789\r\n4\r\nmore\r\n0\r\n\r\n", ()),
    "neither, all bytes": (UNLENGTHED, ("closed",)),
    "neither, fewer bytes": (part(WHOLE, body=BODY[4:7]), ()),
    "neither, more bytes": (part(WHOLE, body=BODY[4:] + b"more"), ()),
}


@pytest.mark.parametrize("ends", ENDS)
@pytest.mark.parametrize("sent", BODIES)
def test_a_resumed_part_is_published_only_when_its_framing_proves_its_end(
    tmp_path, capsys, monkeypatch, short_reads, sent: str, ends: str
) -> None:
    second, published = BODIES[sent]
    if ends == "the deadline runs out":  # `pull` has no --timeout of its own: its connection has one
        monkeypatch.setitem(connection.Connection.__init__.__kwdefaults__, "timeout", wait_bound())
        made = connection.Connection.__init__

        def with_a_deadline(self: connection.Connection, *args: object, **kwargs: object) -> None:
            made(self, *args, **kwargs)
            self.within(scaled(2.0))

        monkeypatch.setattr(connection.Connection, "__init__", with_a_deadline)
    for before in (None, b"as it was"):
        out = tmp_path / ("new" if before is None else "existing")
        if before is not None:
            out.mkdir()
            (out / "a.bin").write_bytes(before)
        with resumed_part(second, "stays" if ends == "the deadline runs out" else ends) as server:
            ended = cli.main(["artifacts", "run-1", "pull", str(out)], environment(tmp_path, server.url))
        assert [headers.get("range") for _, headers in server.asked[1:]] == [None, "bytes=4-"]
        stderr = capsys.readouterr().err
        if ends in published:
            assert ended == 0 and (out / "a.bin").read_bytes() == BODY, stderr
            assert left_under(out) == ["a.bin"]
        else:
            assert ended == failure.UNREACHABLE and "the file is not taken" in stderr, stderr
            assert left_under(out) == ([] if before is None else ["a.bin"])
            assert before is None or (out / "a.bin").read_bytes() == before


def test_a_part_without_a_length_that_stays_open_is_not_shown(tmp_path, capsysbinary, short_reads) -> None:
    with resumed_part(UNLENGTHED, "stays") as server:
        ended = cli.main(["artifacts", "run-1", "show", "a.bin"], environment(tmp_path, server.url))
    assert ended == failure.UNREACHABLE
    assert capsysbinary.readouterr().out == b""


@pytest.mark.parametrize("ends", ["announced", "closed"])
def test_over_tls_a_part_without_a_length_ends_only_with_tls_s_closing_message(
    tmp_path, capsys, certificates, short_reads, ends: str  # noqa: F811 - the fixture
) -> None:
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(certificates / "loopback.pem", certificates / "loopback.key")
    out = tmp_path / "out"
    with resumed_part(UNLENGTHED, ends, tls) as server:
        env = environment(tmp_path, server.url)
        added = ["context", "add", "it", "--url", server.url, "--ca-file", str(certificates / "ca.pem")]
        del env["RALPHD_CONTROLLER"]
        assert cli.main(added, env) == 0 and cli.main(["context", "use", "it"], env) == 0
        ended = cli.main(["artifacts", "run-1", "pull", str(out)], env)
    if ends == "announced":
        assert ended == 0 and (out / "a.bin").read_bytes() == BODY
    else:
        assert ended == failure.UNREACHABLE and left_under(out) == []
        assert "the file is not taken" in capsys.readouterr().err


def pulled_in_turn(tmp_path: Path, *answers: bytes) -> tuple[int, list[tuple[str | None, str | None]]]:
    """The exit code of a pull of one artifact whose downloads get `answers` one after another, each on a
    connection that is closed then, and the ``Range`` and ``If-Range`` of each."""
    left = iter(answers)

    def script(path: str, headers: dict[str, str]) -> tuple[bytes, bool]:
        if path.startswith("/api/v1/runs/run-1/artifacts?"):
            return listing("a.bin"), True
        return next(left), False

    with Scripted(script) as server:
        ended = cli.main(["artifacts", "run-1", "pull", str(tmp_path / "out")], environment(tmp_path, server.url))
    return ended, [(headers.get("range"), headers.get("if-range")) for _, headers in server.asked[1:]]


def cut_whole(*tags: str, body: bytes = BODY) -> bytes:
    """A ``200`` of `body` that is cut after its first four bytes."""
    return head("200 OK", *tags, f"Content-Length: {len(body)}", "Connection: close") + body[:4]


@pytest.mark.parametrize("blanks", ["", " \t"], ids=["no blanks", "blanks after the values"])
def test_a_200_to_a_resume_replaces_what_was_kept(tmp_path, blanks: str) -> None:
    new = b"abcdefghijkl"
    whole = head("200 OK", f'ETag: "v2"{blanks}', f"Content-Length: 12{blanks}", "Connection: close") + new
    ended, asked = pulled_in_turn(tmp_path, cut_whole(ETAG + blanks), whole)
    assert ended == failure.DONE
    assert (tmp_path / "out" / "a.bin").read_bytes() == new and left_under(tmp_path / "out") == ["a.bin"]
    assert asked == [(None, None), ("bytes=4-", '"v1"')]


def test_a_200_whose_length_begins_with_zeros_is_taken_and_gone_on_with(tmp_path) -> None:
    first = head("200 OK", ETAG, f"Content-Length: {10:030}", "Connection: close") + BODY[:4]
    ended, asked = pulled_in_turn(tmp_path, first, part("Content-Length: 6", WHOLE, body=BODY[4:]))
    assert ended == failure.DONE and (tmp_path / "out" / "a.bin").read_bytes() == BODY
    assert asked == [(None, None), ("bytes=4-", '"v1"')]


def test_a_tag_of_any_bytes_that_a_tag_may_have_is_gone_on_with(tmp_path) -> None:
    tag = '"!#~\x80v\xe9\xff"'
    rest = part("Content-Length: 6", WHOLE, body=BODY[4:], tags=(f"ETag: {tag}",))
    ended, asked = pulled_in_turn(tmp_path, cut_whole(f"ETag: {tag}"), rest)
    assert ended == failure.DONE and (tmp_path / "out" / "a.bin").read_bytes() == BODY
    assert asked == [(None, None), ("bytes=4-", tag)]


@pytest.mark.parametrize("told", ['"v1"', '"v2"'], ids=["the earlier version", "the version kept"])
def test_a_206_is_held_to_the_version_that_started_again(tmp_path, told: str) -> None:
    new = b"abcdefghij"
    ended, asked = pulled_in_turn(
        tmp_path,
        cut_whole(ETAG),
        cut_whole('ETag: "v2"', body=new),
        part("Content-Length: 6", WHOLE, body=new[4:], tags=(f"ETag: {told}",)),
    )
    assert asked == [(None, None), ("bytes=4-", '"v1"'), ("bytes=4-", '"v2"')]
    if told == '"v2"':
        assert ended == failure.DONE and (tmp_path / "out" / "a.bin").read_bytes() == new
    else:
        assert ended == failure.UNREACHABLE and left_under(tmp_path / "out") == []


@pytest.mark.parametrize(
    "tags", [(), ('ETag: W/"v1"',), (ETAG, 'ETag: "v2"')], ids=["no tag", "a weak tag", "two tags"]
)
def test_a_cut_200_without_one_strong_tag_is_asked_for_whole_again(tmp_path, tags: tuple[str, ...]) -> None:
    ended, asked = pulled_in_turn(tmp_path, cut_whole(*tags), answer(BODY, *tags, "Connection: close"))
    assert ended == failure.DONE and (tmp_path / "out" / "a.bin").read_bytes() == BODY
    assert asked == [(None, None), (None, None)]


def test_a_download_that_never_gets_further_is_given_up(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(pull, "FIRST_DELAY", 0.001)
    monkeypatch.setattr(pull, "MOST_DELAY", 0.001)

    def script(path: str, headers: dict[str, str]) -> tuple[bytes, bool]:
        if path.startswith("/api/v1/runs/run-1/artifacts?"):
            return listing("a.bin"), True
        return head("200 OK", "Content-Length: 10", "Connection: close"), False

    with Scripted(script) as server:
        ended = cli.main(["artifacts", "run-1", "pull", str(tmp_path / "out")], environment(tmp_path, server.url))
    assert ended == failure.UNREACHABLE and left_under(tmp_path / "out") == []
    assert len(server.asked) == 1 + pull.ATTEMPTS
    assert not any("range" in headers for _, headers in server.asked)  # without an ETag nothing is resumed


LONE_SURROGATE = "lone_surrogate"  # by name: the reports of a test run hold its parameters as UTF-8


@pytest.mark.parametrize(
    "name",
    ["../outside", "/etc/outside", "a/../../outside", "..", ".", "", "a//b", "a/", "a\x00b", "a\x1bb", LONE_SURROGATE],
)
def test_a_name_that_would_leave_the_destination_pulls_nothing(tmp_path, capsys, name: str) -> None:
    if name == LONE_SURROGATE:
        name = "a\udcffb"

    def script(path: str, headers: dict[str, str]) -> tuple[bytes, bool]:
        if path.startswith("/api/v1/runs/run-1/artifacts?"):
            return listing("harmless", name), True
        return answer(BODY), True

    out = tmp_path / "in" / "out"
    with Scripted(script) as server:
        ended = cli.main(["artifacts", "run-1", "pull", str(out)], environment(tmp_path, server.url))
    assert ended == failure.REFUSED
    assert left_under(tmp_path) == [] and not out.exists()
    assert len(server.asked) == 1
    assert "out of the destination" in capsys.readouterr().err


def test_a_link_in_the_destination_is_not_followed_out_of_it(tmp_path) -> None:
    outside, out = tmp_path / "outside", tmp_path / "out"
    outside.mkdir()
    out.mkdir()
    (outside / "kept").write_bytes(b"kept")
    (out / "name").symlink_to(outside / "kept")
    (out / "directory").symlink_to(outside)

    def script(names: tuple[str, ...]) -> Callable[[str, dict[str, str]], tuple[bytes, bool]]:
        def answering(path: str, headers: dict[str, str]) -> tuple[bytes, bool]:
            if path.startswith("/api/v1/runs/run-1/artifacts?"):
                return listing(*names), True
            return answer(BODY, "Connection: close"), False

        return answering

    # a link under the artifact's own name is replaced by the file
    with Scripted(script(("name",))) as server:
        assert cli.main(["artifacts", "run-1", "pull", str(out)], environment(tmp_path, server.url)) == 0
    assert not (out / "name").is_symlink() and (out / "name").read_bytes() == BODY
    # a link in the place of a directory is not gone through
    with Scripted(script(("directory/file",))) as server:
        assert cli.main(["artifacts", "run-1", "pull", str(out)], environment(tmp_path, server.url)) != 0
    assert left_under(outside) == ["kept"] and (outside / "kept").read_bytes() == b"kept"
